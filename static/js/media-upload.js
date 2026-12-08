// Upload from the browser into the media library (card assignment form).
// Only active when the library is mounted writable - the template leaves out
// data-upload-url otherwise.
//
// One request per file, sent one after the other, with the raw file as the
// body (see media_upload() in app.py): that gives a real per-file progress
// bar, and only ever ties up one of gunicorn's two workers, so the ESPuinos
// keep getting their manifests while a large audiobook is on its way.
(function () {
	"use strict";

	function initUpload(box) {
		var uploadUrl = box.dataset.uploadUrl;
		var labels = JSON.parse(document.getElementById("media-upload-labels").textContent);
		var extensions = labels.extensions || [];
		var targetInput = document.getElementById("upload-target");
		var filesInput = document.getElementById("upload-files-input");
		var folderInput = document.getElementById("upload-folder-input");
		var listEl = document.getElementById("upload-list");
		var summaryEl = document.getElementById("upload-summary");
		// The card form's tree, or the Media page's - whichever this page has.
		var tree = document.getElementById("media-tree") || document.getElementById("media-manager");

		var queue = [];
		var busy = false;

		function cleanPath(path) {
			return path.replace(/\\/g, "/").split("/").filter(function (part) {
				return part.trim() !== "";
			}).join("/");
		}

		function isAudio(name) {
			var dot = name.lastIndexOf(".");
			return dot !== -1 && extensions.indexOf(name.substring(dot).toLowerCase()) !== -1;
		}

		// Hidden files and folders (.DS_Store, macOS "._" twins, .git, ...)
		// would be refused by the server anyway; dropping them quietly here
		// keeps a folder upload's list down to what actually matters.
		function isHidden(relName) {
			return relName.split("/").some(function (part) {
				return part.charAt(0) === ".";
			});
		}

		function addRow(relName) {
			var li = document.createElement("li");
			var nameSpan = document.createElement("span");
			nameSpan.className = "upload-name";
			nameSpan.textContent = relName;
			var status = document.createElement("span");
			status.className = "upload-status muted";
			status.textContent = labels.queued;
			var bar = document.createElement("progress");
			bar.max = 100;
			bar.value = 0;
			bar.hidden = true;
			li.appendChild(nameSpan);
			li.appendChild(bar);
			li.appendChild(status);
			listEl.appendChild(li);
			return { li: li, bar: bar, status: status };
		}

		function enqueue(fileList, fromFolder) {
			var target = cleanPath(targetInput.value);
			var skipped = 0;
			Array.prototype.forEach.call(fileList, function (file) {
				var relName = cleanPath(fromFolder && file.webkitRelativePath ? file.webkitRelativePath : file.name);
				if (isHidden(relName)) {
					return;
				}
				if (!isAudio(relName)) {
					skipped++;
					return;
				}
				queue.push({ file: file, dir: target, name: relName, row: addRow(target ? target + "/" + relName : relName) });
			});
			if (skipped) {
				summaryEl.textContent = labels.skippedNonAudio.replace("{num}", skipped);
				summaryEl.hidden = false;
			} else {
				summaryEl.hidden = true;
			}
			if (!busy) {
				runQueue(target);
			}
		}

		function send(item) {
			return new Promise(function (resolve) {
				var row = item.row;
				var xhr = new XMLHttpRequest();
				xhr.open("POST", uploadUrl + "?dir=" + encodeURIComponent(item.dir) + "&name=" + encodeURIComponent(item.name));
				xhr.setRequestHeader("X-MediaHub-Write", "1");
				xhr.setRequestHeader("Content-Type", "application/octet-stream");
				row.status.textContent = labels.uploading;
				row.bar.hidden = false;
				xhr.upload.addEventListener("progress", function (event) {
					if (event.lengthComputable) {
						row.bar.value = Math.round((event.loaded / event.total) * 100);
					}
				});
				function finish(ok, message) {
					row.bar.hidden = true;
					row.status.textContent = message;
					row.status.className = "upload-status " + (ok ? "upload-ok" : "upload-error");
					resolve(ok);
				}
				xhr.addEventListener("load", function () {
					var data = null;
					try {
						data = JSON.parse(xhr.responseText);
					} catch (e) {
						// Anything but our JSON - most likely the login page the
						// redirect landed on after the session ran out.
						finish(false, labels.notLoggedIn);
						return;
					}
					if (xhr.status === 200 && data && data.ok) {
						finish(true, labels.done);
					} else {
						finish(false, (data && data.error) || labels.failed);
					}
				});
				xhr.addEventListener("error", function () {
					finish(false, labels.failed);
				});
				xhr.addEventListener("abort", function () {
					finish(false, labels.failed);
				});
				xhr.send(item.file);
			});
		}

		function runQueue(target) {
			if (!queue.length) {
				busy = false;
				if (tree) {
					tree.dispatchEvent(new CustomEvent("mh:media-changed", { detail: { path: target } }));
				}
				return;
			}
			busy = true;
			var item = queue.shift();
			send(item).then(function () {
				runQueue(item.dir || target);
			});
		}

		document.getElementById("upload-files-btn").addEventListener("click", function () {
			filesInput.click();
		});
		document.getElementById("upload-folder-btn").addEventListener("click", function () {
			folderInput.click();
		});
		filesInput.addEventListener("change", function () {
			enqueue(filesInput.files, false);
			filesInput.value = "";
		});
		folderInput.addEventListener("change", function () {
			enqueue(folderInput.files, true);
			folderInput.value = "";
		});

		// "Upload here" on a folder in the tree (media-browser.js).
		if (tree) {
			tree.addEventListener("mh:upload-target", function (event) {
				targetInput.value = event.detail.path || "";
				box.scrollIntoView({ behavior: "smooth", block: "center" });
				targetInput.focus();
			});
		}

		// Saving the card navigates away and would cut a running upload off.
		window.addEventListener("beforeunload", function (event) {
			if (busy) {
				event.preventDefault();
				event.returnValue = labels.leaveWarning;
				return labels.leaveWarning;
			}
		});
	}

	document.addEventListener("DOMContentLoaded", function () {
		var box = document.getElementById("media-upload");
		if (box && box.dataset.uploadUrl) {
			initUpload(box);
		}
	});
})();
