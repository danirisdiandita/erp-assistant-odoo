# ERP Assistant for Odoo

An AI chat assistant that works inside Odoo. Users ask in plain language; the assistant
reads with their own access rights and proposes every change as a card they approve.

Branches follow Odoo versions: `17.0`, `18.0`, `19.0`. Each holds the modules at its root,
ready for an addons path.

| Module | What it adds |
|---|---|
| `erp_assistant` | The chat, AI provider settings, app access, generic tools, audit log |
| `erp_assistant_account` | Invoices: draft, post, send, pay, credit |
| `erp_assistant_sale` | Sales orders: confirm, invoice, send, cancel |
| `erp_assistant_purchase` | Purchase orders: confirm, email, bill, cancel |
| `erp_assistant_stock` | Stock levels and transfers |
| `erp_assistant_crm` | Leads: win, lose, move, convert |
| `erp_assistant_mail` | Notes, emails and activities on any record |

Skill modules install by themselves when their app is installed.

## Install

1. Put this branch on your Odoo addons path.
2. `pip install -r requirements.txt` on the Odoo server (Odoo.sh does this for you).
3. Install **ERP Assistant** from Apps, open it, then **Settings** in its profile menu:
   pick Claude (Anthropic), OpenAI or OpenRouter, paste your API key, choose the apps it may use.

Replies continue in the background, so set `max_cron_threads` to at least 1, and
`limit_time_real` and `limit_time_real_cron` to at least twice your slowest model call.

## Privacy

Chat messages, attached files and the record data the assistant reads are sent to the AI
provider you choose. API keys stay on the server.

## License

LGPL-3. Developed in a separate repository; this one is generated for the Odoo Apps Store.
