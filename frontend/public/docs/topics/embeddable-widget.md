Any agent can be exposed as a small chat widget you embed on an external website — your marketing
site, a support portal, anywhere outside Meridian itself.

1. Open the agent, turn on **Embeddable chat widget**.
2. Add the exact origins (scheme + host + port, no path) allowed to use it — leaving this empty
   means no origin is allowed, so set it before you need the widget live.
3. Mark the documents it may use as **Public** (open a document, then **Access & classification**, or
   choose it when uploading). The widget never uses any other document, so with none marked it
   cannot answer from your content. Only administrators can make a document public. For a
   [Knowledge Source](/docs/knowledge-sources), set its default visibility to `public` and sync it.
4. Save. An **embed snippet** appears: a single `<script>` tag referencing this agent. Paste it
   into the target site's HTML.

Each visitor can send 20 messages a minute. All visitors of one widget together can send 1,000 a day;
the platform operator can change that in [Platform Settings](/docs/platform-settings).

If the widget is ever compromised or you just want a clean break, **Rotate widget id** invalidates
the current snippet immediately — update it wherever it's embedded afterward, or the old snippet
stops working.

![Agent widget settings with embed snippet](/docs/images/widget-embed.png)
