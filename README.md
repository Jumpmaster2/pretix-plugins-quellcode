# Quellcode der pretix-Plugins

Quellcode der eigenen Plugins, die zusammen mit [pretix](https://pretix.eu/) auf
tickets.maiexpress.de laufen.

Dies ist kein offizielles Angebot von pretix und nicht von der pretix GmbH autorisiert.
„pretix“ ist eine eingetragene Marke der pretix GmbH.

| Bestandteil | Version | Quelle |
|---|---|---|
| pretix, unverändert | 2026.10.2 | https://github.com/pretix/pretix/tree/v2026.10.2 |
| Mai Express Design | 1.8.0 | `pretix-maiexpress-theme/` |
| PayPal (klassisch, ohne API) | 1.4.0 | `pretix-paypal-standard/` |

## Lizenz

Die Plugins stehen unter derselben Lizenz wie pretix: GNU Affero General Public License,
Version 3, mit den zusätzlichen Bedingungen aus der Datei [LICENSE](LICENSE).

Ausgenommen ist die Schrift Space Grotesk in
`pretix-maiexpress-theme/pretix_maiexpress_theme/static/pretix_maiexpress_theme/fonts/`.
Sie steht unter der SIL Open Font License 1.1 (`OFL-SpaceGrotesk.txt` im selben Ordner).

## Installation

In die Python-Umgebung von pretix installieren, danach wie bei pretix üblich migrieren,
statische Dateien sammeln und die Dienste neu starten:

```sh
pip install ./pretix-maiexpress-theme ./pretix-paypal-standard
python -m pretix migrate
python -m pretix rebuild
```

Das Design wirkt nur beim Veranstalter mit dem Kürzel `maiexpress`.
Seit 1.4.0 gibt es dort zusätzlich lesende API-Abfragen unter `app_checkout/` (Zahlungsarten, Gebühr, Zahlungsdaten einer Bestellung).
Seit 1.5.0 kommen Wege für die Anmeldung aus der eigenen App dazu (`app_customers/`: anmelden, registrieren, Passwort).
Seit 1.6.0 können Kunden Angaben zu Zusatzprodukten ohne Eintritt (z. B. Größe und Name auf dem Pulli) nach der Bestellung nicht mehr ändern.
Seit 1.7.0 kommen Wege dazu, um die E-Mail-Adresse zu ändern und ein Passwort über einen Link festzulegen. Die Links in diesen Mails führen auf die Website (Einstellung `MAIEXPRESS_WEBSITE_URL`).

Seit 1.8.0 liefert die Bestellabfrage auf Wunsch der Website (`?website=1`) einen direkten Startlink für PayPal. Er kommt aus dem PayPal-Plugin ab 1.4.0, das danach auf die Website zurückführt (Einstellung `PAYPAL_STANDARD_WEBSITE_ORDER_URLS`).
