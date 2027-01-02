Two kinds of tools an agent can call during a conversation:

- **Built-in** — always available, not editable here: `calculator`, `get_weather`, `get_news`,
  `get_google_search`, `search_knowledge_base`, `search_document`, `lookup_iam_user`, and
  `lookup_iam_tenant`.
- **Definitions you create** under **Tools → New tool definition** — a **Name**, a **Description**
  (this is what the LLM itself reads to decide when to call it, so be specific), and a **Category**.
  Only the **CUSTOM** category with a **Webhook URL** filled in becomes a real, callable tool:
  pick **POST** (the tool's input arrives as a JSON body, `{ input }`) or **GET** (as a query
  parameter, `?input=...`). Every other category is saved as metadata only, for now — useful for
  documenting a capability before it's wired up, but an agent can't actually invoke it.

**Headers** are optional, for example an API key the tool needs. Their values are stored encrypted
and never shown again; the key icon next to a tool replaces them.

Use the switch next to a definition to take it out of chat for now, or the bin icon to delete it for
good.

Before any tool runs, the chat shows its name and the exact input it would get, and waits for
**Allow** or **Don't allow**.

If a **POST** tool fails after the request was sent, it is not sent again, because the first attempt
may have worked (an order may already exist). A **GET** tool is retried. When a tool's address
redirects to another website, the headers you set are not sent there.

A custom tool missing its URL shows a warning in the list instead of silently doing nothing.

![Tools list, built-in and custom](/docs/images/tools-list.png)
