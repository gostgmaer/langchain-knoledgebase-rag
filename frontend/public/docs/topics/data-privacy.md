What actually gets stored, in plain terms.

- **Your chats are stored until you delete them**, so you can come back to them. Deleting one in
  [Chat](/docs/chat) removes its messages, feedback, search records and everything the assistant
  learned from it, for good. Its token and cost numbers leave the [Usage](/docs/usage) page too.
- **What the assistant remembers about you** is listed in [Settings](/docs/settings), where you can
  delete it. Only you can see that list.
- **The [Retrieval Log](/docs/retrieval) and [Search](/docs/search) keep no question text**, only a
  SHA-256 hash of it — enough to tell "this is the same question as before".
- **Feedback comments are stored as the text you typed**, by design — a thumbs-down comment is
  explicit input meant to be read by whoever reviews it on [Feedback](/docs/feedback) or
  [Analytics](/docs/analytics). This is deliberately different from query storage above.
- **Source credentials are encrypted at rest.** An API token, app registration secret, or bot
  token entered when connecting a [Knowledge Source](/docs/knowledge-sources) is never shown back
  in plain text after saving.
- **Deleting a document deletes its search index and the uploaded file**, and cannot be undone. The
  original of a document from a connected source stays in that source. A document superseded by a newer
  version isn't deleted, just marked superseded; it stays out of search results but its history is
  kept.
- **Permissions mirror the source, not the other way around.** When a connector supports its own
  access rules (Confluence, SharePoint, Teams, private Slack channels), Meridian mirrors who could
  already see that content in the original system — see
  [Permissions and identity mappings](/docs/permissions). It doesn't grant access beyond what the
  source itself allowed.
- **Configuration changes are audited**, not content. [Observability](/docs/observability)'s audit
  trail records who changed what setting and when — not what anyone asked in chat.
- **An API key is shown exactly once**, at creation. After that, only a short prefix is ever shown
  again — enough to recognize which key is which, not enough to use it. See
  [API Keys](/docs/api-keys).

![Data handling overview](/docs/images/data-privacy.png)
