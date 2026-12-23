"""Hardcoded mockup replies, so the chat works without an AI provider or API key."""
import re
import time

from .base import ProviderTurn

# Pause between streamed words, so mockup replies type out like real ones.
WORD_DELAY = 0.02

MOCK_REPLIES = [
    (
        ("invoice", "faktur"),
        "Mockup reply: here is what a draft invoice would look like.\n"
        "\n"
        "Customer: Azure Interior\n"
        "- Office Desk: 5 x 150.00 = 750.00\n"
        "- Installation: 1 x 50.00 = 50.00\n"
        "\n"
        "Untaxed amount: 800.00\n"
        "Tax (15%): 120.00\n"
        "Total: 920.00\n"
        "Status: Draft\n"
        "\n"
        "This is a mockup. No invoice was created in Odoo.",
    ),
    (
        ("customer", "partner", "pelanggan"),
        "Mockup reply: customers matching your search.\n"
        "\n"
        "1. Deco Addict (Brussels, Belgium)\n"
        "2. Azure Interior (Fremont, United States)\n"
        "3. Gemini Furniture (Fairfield, United States)\n"
        "\n"
        "This is a mockup list. No real search was run.",
    ),
    (
        ("product", "produk"),
        "Mockup reply: products and their sales prices.\n"
        "\n"
        "- Office Desk: 150.00\n"
        "- Office Chair: 70.00\n"
        "- Large Cabinet: 320.00\n"
        "- Desk Lamp: 25.00\n"
        "\n"
        "This is a mockup list. Prices are not read from Odoo.",
    ),
    (
        ("hello", "hi", "halo"),
        "Hello! I'm ERP Assistant, running in mockup mode.\n"
        "\n"
        "I can help you:\n"
        "- Create draft invoices\n"
        "- Find customers\n"
        "- Look up products and prices\n"
        "\n"
        "Replies are mockups for now, so nothing is changed in Odoo.",
    ),
]

FALLBACK_REPLY = (
    "This is a mockup reply. The AI isn't connected yet.\n"
    "\n"
    "To use a real AI model, choose a provider in Settings > ERP Assistant."
)


def mock_reply(text):
    words = set("".join(c if c.isalnum() else " " for c in text.lower()).split())
    lowered = text.lower()
    for keywords, reply in MOCK_REPLIES:
        # Short keywords match whole words only, so "hi" does not fire on "this".
        if any(k in words if len(k) <= 4 else k in lowered for k in keywords):
            return reply
    return FALLBACK_REPLY


class ManualProvider:
    name = "manual"

    def stream(self, system, history, tools):
        text = mock_reply(next((m["content"] for m in reversed(history) if m["role"] == "user"), ""))
        for piece in re.findall(r"\S+\s*|\s+", text):
            time.sleep(WORD_DELAY)
            yield piece
        return ProviderTurn(text=text, model="manual")
