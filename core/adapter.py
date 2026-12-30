from allauth.account.adapter import DefaultAccountAdapter


class AccountAdapter(DefaultAccountAdapter):
    """Accounts come from ERPNext or the admin, never from self-registration."""

    def is_open_for_signup(self, request):
        return False
