// Cloudflare Worker: eBay Marketplace Account Deletion notification endpoint.
//
// Why: eBay requires production apps to receive account-deletion notices. This
// tool stores no other eBay user's data, so this endpoint just answers eBay's
// verification challenge and acknowledges (200) any deletion POSTs — nothing to
// store or act on. It's free and always-on (unlike the localhost app).
//
// Deploy (no CLI needed):
//   1. dash.cloudflare.com -> sign up / log in (free)
//   2. Workers & Pages -> Create -> Create Worker -> name it e.g. "ebay-deletion"
//   3. Paste this whole file over the default code -> Deploy
//   4. Copy the Worker URL, e.g. https://ebay-deletion.<subdomain>.workers.dev
//   5. In the eBay portal notification page:
//        Endpoint            = that Worker URL
//        Verification token  = the token below
//      Save -> eBay sends a challenge -> keyset activates.

const VERIFICATION_TOKEN = "P9FhCvuK4AVUm53ltXXPkwqLCQNvAmTdqGULNsCyDfTdBrFw";

export default {
  async fetch(request) {
    const url = new URL(request.url);

    if (request.method === "GET") {
      const challengeCode = url.searchParams.get("challenge_code");
      if (challengeCode) {
        // eBay expects SHA-256(challengeCode + verificationToken + endpointURL),
        // hex-encoded. endpointURL = the exact URL eBay called (no query string).
        const endpoint = url.origin + url.pathname;
        const data = challengeCode + VERIFICATION_TOKEN + endpoint;
        const digest = await crypto.subtle.digest(
          "SHA-256", new TextEncoder().encode(data));
        const hex = [...new Uint8Array(digest)]
          .map((b) => b.toString(16).padStart(2, "0")).join("");
        return new Response(JSON.stringify({ challengeResponse: hex }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response("ok", { status: 200 });
    }

    // POST = an account-deletion notification. We keep no other users' data,
    // so just acknowledge it.
    return new Response(null, { status: 200 });
  },
};
