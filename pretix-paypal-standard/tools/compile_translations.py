"""Compile the shipped translation catalogs; Babel is a pretix dependency."""
from pathlib import Path

from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po

root = Path(__file__).resolve().parents[1] / 'pretix_paypal_standard' / 'locale'
for source in root.glob('*/LC_MESSAGES/django.po'):
    with source.open('rb') as f:
        catalog = read_po(f)
    with source.with_suffix('.mo').open('wb') as f:
        write_mo(f, catalog)
    print(source.with_suffix('.mo').relative_to(root.parent))
