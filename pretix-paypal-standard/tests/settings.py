from pretix.testutils.settings import *  # noqa: F401,F403

SITE_URL = 'https://tickets.example.org'
ALLOWED_HOSTS = ['*']
SECRET_KEY = 'test-only-paypal-standard-signing-key'
DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
# Use the upstream test settings, including their DisableMigrations scheme.
# The plugin migration is separately checked against its model state/schema.
