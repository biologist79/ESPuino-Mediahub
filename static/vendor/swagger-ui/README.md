# Swagger UI

`swagger-ui-dist` 5.36.0 from npm (Apache-2.0, see LICENSE and NOTICE), used
by the API documentation page (`/api-docs`). Shipped with the hub instead of
loaded from a CDN, so the page works without internet and no third party sees
it being opened.

Only the two files the page needs are kept. The source-map reference at the
end of `swagger-ui.css` is removed, because the map is not shipped.

To update: `npm pack swagger-ui-dist@<version>`, copy `swagger-ui-bundle.js`,
`swagger-ui.css`, `LICENSE` and `NOTICE` from the package, drop the
`sourceMappingURL` line from the CSS, and change the version here.
