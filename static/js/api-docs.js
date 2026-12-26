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
