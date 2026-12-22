/**
 * The web app on Cloudflare. A Worker request on the free plan has 10 ms of processor time, less
 * than a page takes to render; a Durable Object has 30 seconds. So the Worker only passes requests
 * on, and one Durable Object runs Next.js. Images and scripts are served before any of this runs.
 */
import { DurableObject } from "cloudflare:workers";
import next from "./.open-next/worker.js";

export class Site extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    // How app/lib/upstream.ts reaches the API, which has no public address.
    globalThis.maxxApi = (url, init) => env.API.getByName("maxx").fetch(url, init);
  }

  fetch(request) {
    return next.fetch(request, this.env, this.ctx);
  }
}

export default {
  fetch: (request, env) => env.SITE.getByName("maxx").fetch(request),
};
