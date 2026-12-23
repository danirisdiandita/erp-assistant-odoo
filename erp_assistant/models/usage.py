from contextlib import contextmanager
from datetime import datetime, time, timedelta

import pytz
from dateutil.relativedelta import relativedelta

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.modules import module
from odoo.tools import format_date

from ..providers import ProviderError

# Providers bill cached input at about these fractions of their input price. An agent
# re-reads the whole chat from the cache on every step, so counting those tokens in full
# would use up a limit many times faster than money is spent.
CACHE_READ_WEIGHT = 0.1
CACHE_WRITE_WEIGHT = 1.25


class ErpAssistantUsage(models.Model):
    """Tokens of every model call: the figures behind the token limits.

    Only server code writes rows. They keep no link to the chat, so they survive it.
    """

    _name = "erp.assistant.usage"
    _description = "ERP Assistant Usage"
    _order = "date desc, id desc"
    _rec_name = "date"

    date = fields.Datetime(required=True, readonly=True, index=True, default=fields.Datetime.now)
    user_id = fields.Many2one("res.users", readonly=True, index=True, ondelete="set null")
    company_id = fields.Many2one("res.company", required=True, readonly=True, ondelete="cascade")
    chat_id = fields.Integer("Chat ID", readonly=True, aggregator=False)
    provider = fields.Char(readonly=True)
    model = fields.Char(readonly=True)
    input_tokens = fields.Integer("Input", readonly=True, help="Input tokens not read from or written to the cache.")
    output_tokens = fields.Integer("Output", readonly=True)
    cache_read_tokens = fields.Integer("Cache read", readonly=True)
    cache_write_tokens = fields.Integer("Cache write", readonly=True)
    tokens = fields.Integer(
        "Counted tokens", readonly=True,
        help="What counts towards the limits: input and output in full, cache reads at 10% and cache writes "
             "at 125%, which is about what providers charge for them.",
    )

    @contextmanager
    def _ledger(self):
        """This model as superuser, in a transaction of its own.

        A chat's transaction is long, sees no other chat's rows, and is rolled back when the
        browser disconnects, yet its tokens are spent. So rows are committed at once, and limits
        are checked against what every chat has committed.
        """
        if module.current_test and not module.current_test._registry_patched:
            yield self.sudo()  # A test's users are not visible to another transaction.
            return
        with self.env.registry.cursor() as cr:
            yield api.Environment(cr, SUPERUSER_ID, {})[self._name]

    @api.model
    def _record(self, message, turn):
        """Store the tokens of ``turn``, the ``ProviderTurn`` behind the assistant ``message``."""
        if message.provider == "manual":
            return
        count = {name: turn.usage.get(name) or 0 for name in ("input", "output", "cache_read", "cache_write")}
        billed_input = (
            count["input"] + count["cache_read"] * CACHE_READ_WEIGHT + count["cache_write"] * CACHE_WRITE_WEIGHT
        )
        with self._ledger() as ledger:
            ledger.create({
                "user_id": self.env.uid,
                "company_id": self.env.company.id,
                "chat_id": message.conversation_id.id,
                "provider": message.provider,
                "model": turn.model,
                "input_tokens": count["input"],
                "output_tokens": count["output"],
                "cache_read_tokens": count["cache_read"],
                "cache_write_tokens": count["cache_write"],
                "tokens": round(billed_input) + count["output"],
            })

    @api.model
    def _check_budget(self):
        """Raise ``ProviderError`` when the current user or company has reached a limit.

        Checked before every model call, so chats running side by side pass a limit by at
        most the call each of them has under way.
        """
        limits = self.env["erp.assistant.connection"]._budget("limits")
        if not any(limits.values()):
            return
        day, next_day = self._period("day")
        month, next_month = self._period("month")
        with self._ledger() as ledger:
            user_tokens = ledger._total([("user_id", "=", self.env.uid), ("date", ">=", day)])
            company_tokens = ledger._total([("company_id", "=", self.env.company.id), ("date", ">=", month)])
        if 0 < limits["user_daily_tokens"] <= user_tokens:
            raise ProviderError(_(
                "You have reached your daily limit of %(limit)s AI tokens. It resets at midnight, on %(date)s.",
                limit=f"{limits['user_daily_tokens']:,}", date=format_date(self.env, next_day),
            ))
        if 0 < limits["company_monthly_tokens"] <= company_tokens:
            raise ProviderError(_(
                "%(company)s has reached its monthly limit of %(limit)s AI tokens. It resets on %(date)s.",
                company=self.env.company.name, limit=f"{limits['company_monthly_tokens']:,}",
                date=format_date(self.env, next_month),
            ))

    @api.model
    def _total(self, domain):
        return self._read_group(domain, aggregates=["tokens:sum"])[0][0] or 0

    @api.model
    def _period(self, unit):
        """The current day or month in the user's timezone: its start as a UTC datetime
        for searching, and the date the next one starts."""
        # Not the context's timezone, which the browser sends.
        timezone = pytz.timezone(self.env.user.tz or "UTC")
        start = pytz.utc.localize(fields.Datetime.now()).astimezone(timezone).date()
        following = start + timedelta(days=1)
        if unit == "month":
            start = start.replace(day=1)
            following = start + relativedelta(months=1)
        midnight = timezone.localize(datetime.combine(start, time.min))
        return midnight.astimezone(pytz.utc).replace(tzinfo=None), following

    @api.model
    def get_summary(self):
        """The current company's counted tokens today and this month, and the month per user,
        highest first. Costs are in USD at the prices now in the settings, or False without them."""
        connection = self.env["erp.assistant.connection"]
        connection._check_admin()
        prices = connection._budget("prices")

        def cost(tokens, output):
            if not any(prices.values()):
                return False
            return round(((tokens - output) * prices["input"] + output * prices["output"]) / 1_000_000, 4)

        company = [("company_id", "=", self.env.company.id)]
        groups = self._read_group(
            company + [("date", ">=", self._period("month")[0])], ["user_id"], ["tokens:sum", "output_tokens:sum"],
        )
        rows = [(user, tokens or 0, output or 0) for user, tokens, output in groups]
        month_tokens = sum(tokens for _user, tokens, _output in rows)
        return {
            "today_tokens": self._total(company + [("date", ">=", self._period("day")[0])]),
            "month_tokens": month_tokens,
            "month_cost": cost(month_tokens, sum(output for _user, _tokens, output in rows)),
            "users": [
                {"name": user.name or _("Deleted user"), "tokens": tokens, "cost": cost(tokens, output)}
                for user, tokens, output in sorted(rows, key=lambda row: row[1], reverse=True)
            ],
        }
