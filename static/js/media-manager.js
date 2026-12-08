// Library management on the Media page: a lazy-loading tree like the card
// form's (media-browser.js), but for looking after the files themselves -
// sizes, which cards use what, and deleting. Delete buttons only appear
// when the library is writable (the template leaves out data-delete-url
// otherwise); an entry a card still plays shows its cards instead and
// stays locked, the server refuses it either way.
(function () {
	"use strict";

	function initManager(root) {
		var listUrl = root.dataset.listUrl;
		var deleteUrl = root.dataset.deleteUrl || "";
		var labels = JSON.parse(document.getElementById("media-manager-labels").textContent);

		// Folders to open again after a rebuild (uploads, a delete), so the
		// admin stays where they were.
		var reopen = {};

		function joinPath(base, name) {
			return base ? base + "/" + name : name;
		}

		function formatSize(bytes) {
			if (bytes === null || bytes === undefined) {
				return "";
			}
			var units = ["B", "KB", "MB", "GB", "TB"];
			var value = bytes;
			var unit = 0;
			while (value >= 1000 && unit < units.length - 1) {
				value /= 1000;
				unit++;
			}
			return (unit === 0 ? value : value.toFixed(1)) + " " + units[unit];
		}

		function fetchListing(path) {
			return fetch(listUrl + "?path=" + encodeURIComponent(path)).then(function (resp) {
				if (!resp.ok) {
					throw new Error("listing failed");
				}
				return resp.json();
			});
		}

		function smallButton(text, extraClass) {
			var btn = document.createElement("button");
			btn.type = "button";
			btn.className = "mt-use-btn" + (extraClass ? " " + extraClass : "");
			btn.textContent = text;
			return btn;
		}

		function usedByText(usedBy) {
			return labels.usedBy.replace("{cards}", usedBy.join(", "));
		}

		// A lock icon in place of the delete button: says why nothing can be
		// deleted here, with the cards in its tooltip.
		function lockBadge(usedBy) {
			var badge = document.createElement("span");
			badge.className = "mt-lock";
			badge.textContent = "🔒";
			badge.title = usedByText(usedBy);
			badge.setAttribute("aria-label", badge.title);
			return badge;
		}

		function deleteEntry(path, isDir, btn) {
			var question = (isDir ? labels.confirmFolder : labels.confirmFile).replace("{path}", path);
			if (!window.confirm(question)) {
				return;
			}
			btn.disabled = true;
			fetch(deleteUrl + "?path=" + encodeURIComponent(path), {
				method: "POST",
				headers: { "X-MediaHub-Write": "1" }
			}).then(function (resp) {
				return resp.json().catch(function () {
					// Anything but our JSON - most likely the login page.
					return { ok: false, error: labels.notLoggedIn };
				});
			}).then(function (data) {
				if (data && data.ok) {
					var cut = path.lastIndexOf("/");
					reload(cut === -1 ? "" : path.substring(0, cut));
				} else {
					btn.disabled = false;
					window.alert((data && data.error) || labels.deleteFailed);
				}
			}).catch(function () {
				btn.disabled = false;
				window.alert(labels.deleteFailed);
			});
		}

		function buildDirNode(path, entry) {
			var li = document.createElement("li");
			li.className = "mt-dir";
			li.dataset.path = path;
			li.dataset.loaded = "false";

			var row = document.createElement("div");
			row.className = "mt-row";

			var toggle = document.createElement("span");
			toggle.className = "mt-toggle";
			toggle.textContent = "▸";

			var icon = document.createElement("span");
			icon.className = "mt-icon";
			icon.textContent = "📁";

			var nameSpan = document.createElement("span");
			nameSpan.className = "mt-name";
			nameSpan.textContent = entry.name;

			var children = document.createElement("ul");
			children.className = "mt-children";
			children.hidden = true;

			row.appendChild(toggle);
			row.appendChild(icon);
			row.appendChild(nameSpan);

			if (labels.uploadHere) {
				var uploadBtn = smallButton(labels.uploadHere);
				uploadBtn.addEventListener("click", function () {
					root.dispatchEvent(new CustomEvent("mh:upload-target", { detail: { path: path } }));
				});
				row.appendChild(uploadBtn);
			}
			if (deleteUrl) {
				if (entry.used_by.length) {
					row.appendChild(lockBadge(entry.used_by));
				} else {
					var deleteBtn = smallButton(labels["delete"], "mt-delete-btn");
					deleteBtn.addEventListener("click", function () {
						deleteEntry(path, true, deleteBtn);
					});
					row.appendChild(deleteBtn);
				}
			}

			li.appendChild(row);
			li.appendChild(children);

			function expand() {
				if (li.dataset.loaded === "true") {
					children.hidden = !children.hidden;
					toggle.textContent = children.hidden ? "▸" : "▾";
					return;
				}
				toggle.textContent = "…";
				fetchListing(path).then(function (data) {
					renderChildren(children, data);
					li.dataset.loaded = "true";
					children.hidden = false;
					toggle.textContent = "▾";
				}).catch(function () {
					toggle.textContent = "▸";
					children.hidden = false;
					children.innerHTML = "";
					var error = document.createElement("li");
					error.className = "mt-empty mt-error";
					error.textContent = labels.listError;
					children.appendChild(error);
				});
			}

			toggle.addEventListener("click", expand);
			nameSpan.addEventListener("click", expand);
			if (reopen[path]) {
				expand();
			}
			return li;
		}

		function buildFileNode(path, entry) {
			var li = document.createElement("li");
			li.className = "mt-file";
			li.dataset.path = path;

			var icon = document.createElement("span");
			icon.className = "mt-icon";
			icon.textContent = "🎵";

			var nameSpan = document.createElement("span");
			nameSpan.className = "mt-name";
			nameSpan.textContent = entry.name;

			var size = document.createElement("span");
			size.className = "mt-size muted";
			size.textContent = formatSize(entry.size);

			li.appendChild(icon);
			li.appendChild(nameSpan);
			li.appendChild(size);

			if (entry.used_by.length) {
				// Shown even when read-only: which cards play a file is useful
				// to know either way.
				li.appendChild(lockBadge(entry.used_by));
			} else if (deleteUrl) {
				var deleteBtn = smallButton(labels["delete"], "mt-delete-btn");
				deleteBtn.addEventListener("click", function () {
					deleteEntry(path, false, deleteBtn);
				});
				li.appendChild(deleteBtn);
			}
			return li;
		}

		function renderChildren(container, data) {
			container.innerHTML = "";
			data.dirs.forEach(function (entry) {
				container.appendChild(buildDirNode(joinPath(data.path, entry.name), entry));
			});
			data.files.forEach(function (entry) {
				container.appendChild(buildFileNode(joinPath(data.path, entry.name), entry));
			});
			if (!data.dirs.length && !data.files.length) {
				var empty = document.createElement("li");
				empty.className = "mt-empty muted";
				empty.textContent = labels.emptyFolder;
				container.appendChild(empty);
			}
		}

		var tree = document.createElement("ul");
		tree.className = "mt-root";
		root.appendChild(tree);

		// Rebuilds the tree from the top, reopening every folder that was
		// open plus `path` and its parents.
		function reload(path) {
			reopen = {};
			root.querySelectorAll(".mt-dir").forEach(function (li) {
				var children = li.querySelector(".mt-children");
				if (li.dataset.loaded === "true" && !children.hidden) {
					reopen[li.dataset.path] = true;
				}
			});
			var parts = path ? path.split("/") : [];
			for (var i = 1; i <= parts.length; i++) {
				reopen[parts.slice(0, i).join("/")] = true;
			}
			fetchListing("").then(function (data) {
				renderChildren(tree, data);
			}).catch(function () {
				tree.innerHTML = "";
				var error = document.createElement("li");
				error.className = "mt-empty mt-error";
				error.textContent = labels.listError;
				tree.appendChild(error);
			});
		}

		reload("");

		// Sent by media-upload.js once a batch of uploads is through.
		root.addEventListener("mh:media-changed", function (event) {
			reload((event.detail && event.detail.path) || "");
		});
	}

	document.addEventListener("DOMContentLoaded", function () {
		var root = document.getElementById("media-manager");
		if (root) {
			initManager(root);
		}
	});
})();
