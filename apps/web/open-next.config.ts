import { defineCloudflareConfig } from "@opennextjs/cloudflare";
import staticAssetsIncrementalCache from "@opennextjs/cloudflare/overrides/incremental-cache/static-assets-incremental-cache";

// Pages render per request (each carries its own CSP nonce); only robots.txt and the sitemap are
// prerendered, so the read-only cache in the Worker's own assets is enough.
export default defineCloudflareConfig({ incrementalCache: staticAssetsIncrementalCache });
