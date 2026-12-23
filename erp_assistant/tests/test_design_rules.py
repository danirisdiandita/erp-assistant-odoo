import re
from pathlib import Path

from odoo.tests import TransactionCase, tagged

BROWSER_DIALOG = re.compile(r"\b(?:window\.)?(?:confirm|alert|prompt)\s*\(")
STATIC_SRC = Path(__file__).resolve().parents[1] / "static" / "src"


@tagged("post_install", "-at_install")
class TestDesignRules(TransactionCase):
    def test_no_browser_default_dialogs(self):
        offenders = [
            f"{path.relative_to(STATIC_SRC)}:{number}: {line.strip()}"
            for path in sorted(STATIC_SRC.rglob("*.js"))
            for number, line in enumerate(path.read_text().splitlines(), 1)
            if BROWSER_DIALOG.search(line)
        ]
        self.assertFalse(
            offenders,
            "Use Odoo dialogs (ConfirmationDialog, AlertDialog, Dialog) instead of browser "
            "popups, see DESIGNS.md:\n" + "\n".join(offenders),
        )
