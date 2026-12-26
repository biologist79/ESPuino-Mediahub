// Renders static/openapi.yaml with the bundled Swagger UI (see
// static/vendor/swagger-ui/README.md). BaseLayout leaves out Swagger's own
// top bar, so the page keeps the hub's header. The first server in the spec
// is "/", which makes "Try it out" call this very hub.
(function () {
	var root = document.getElementById("swagger-ui");
	if (!root || typeof SwaggerUIBundle === "undefined") {
		return;
	}
	window.ui = SwaggerUIBundle({
		url: root.dataset.specUrl,
		domNode: root,
		layout: "BaseLayout",
		deepLinking: true,
		persistAuthorization: false,
		defaultModelsExpandDepth: 0,
	});
})();

// Copy button next to the API key.
(function () {
	var button = document.getElementById("api-key-copy");
	var field = document.getElementById("api-key");
	if (!button || !field) {
		return;
	}
	button.addEventListener("click", function () {
		var label = button.textContent;
		var done = function () {
			button.textContent = button.dataset.done;
			setTimeout(function () { button.textContent = label; }, 1500);
		};
		if (navigator.clipboard && window.isSecureContext) {
			navigator.clipboard.writeText(field.value).then(done);
		} else {
			// Plain http on the LAN is no secure context, so the Clipboard API is
			// not available there: fall back to selecting and copying.
			field.select();
			document.execCommand("copy");
			done();
		}
	});
})();
