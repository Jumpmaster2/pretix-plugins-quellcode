# pretix-paypal-standard

Eigenständiges Zahlungsplugin für **pretix 2026.9.1** (Laufzeit-Kompatibilitätsangabe
`pretix>=2026.9.1`, Pluginversion 1.4.0). Es verwendet das klassische
PayPal Payments Standard mit Empfänger-E-Mail-Adresse und IPN. Client-ID,
Secret oder sonstige API-Zugangsdaten werden nicht benötigt.

## Installation und Einrichtung

In die bestehende pretix-Umgebung installieren, anschließend die normalen
pretix-Migrationen und den normalen Static-/Übersetzungs-Deploymentprozess
anwenden und die pretix-Prozesse neu starten. Dieses Repository nimmt keine
Serveränderungen vor.

```sh
/path/to/pretix/venv/bin/pip install /path/to/pretix-paypal-standard
/path/to/pretix/venv/bin/python -m pretix migrate
/path/to/pretix/venv/bin/python -m pretix collectstatic --noinput
```

In der Veranstaltung das Plugin **PayPal (klassisch, ohne API)** aktivieren.
Unter Zahlungsarten den Anbieter konfigurieren und aktivieren:

- PayPal-E-Mail-Adresse des Empfängers, z. B. `seller@example.org` (Pflichtfeld).
- Live oder Sandbox. Standard ist Live; für Tests explizit Sandbox wählen.
- Optional ein Präfix für die Artikelbezeichnung.
- Die normalen pretix-Gebührenfelder für festen Betrag, Prozentsatz und
  Rückwärtsberechnung sowie die übrigen Verfügbarkeitsfelder der Basisklasse.

Die Gebühr wird durch `BasePaymentProvider.calculate_fee()` berechnet. Das
Plugin sendet **`OrderPayment.amount` einschließlich Gebühr** an PayPal und
vergleicht IPNs mit genau diesem Betrag. Es berechnet die Gebühr nicht erneut.
Der pretix-Testmodus schaltet PayPal nicht automatisch auf Sandbox um; ein
entsprechender Hinweis erscheint bei der Zahlungswahl.

**Erstattungen müssen von Hand im PayPal-Konto durchgeführt werden.** Das
Plugin bietet keine automatischen Erstattungen an. Der Shop muss aus dem
Internet per HTTPS erreichbar sein, damit PayPal IPNs zustellen kann. Bei
PayPal muss IPN für das verwendete Konto verfügbar und gegebenenfalls
aktiviert sein. Die konkrete `notify_url` wird je Zahlungsversuch übergeben.

Das eingebaute `pretix.plugins.paypal2` kann parallel installiert und aktiviert
sein. Paket, Provider `paypal_standard`, Einstellungen, Log-Aktionen und
URL-Namespace `plugins:pretix_paypal_standard` sind eigenständig.

## Nach pretix-Updates

Das Plugin ist gegen pretix 2026.9.1 geprüft. Nach jedem pretix-Update die
Tests mit `.venv/bin/python -m pytest` laufen lassen und eine Testzahlung machen.

## Zahlungsablauf und Sicherheit

Nach der verbindlichen Bestellung liefert `execute_payment()` einen direkten
GET-Redirect auf `/cgi-bin/webscr` bei `www.paypal.com` bzw.
`www.sandbox.paypal.com`. Die pretix-API sieht dafür ausdrücklich die Rückgabe
einer URL vor. Standard benötigt hier keine geheimen API-Zugangsdaten. Ein
Zwischenformular mit JavaScript und zusätzlichen CSP-Freigaben ist deshalb
nicht erforderlich. Alle Parameter werden URL-kodiert. `lc` wird als Länderkennung aus der
gewählten Sprache abgeleitet (z. B. DE, bei Englisch ohne Region US). Die Artikelbezeichnung
enthält Präfix, Veranstaltungsname und Bestellcode (maximal 127 Zeichen).

`invoice` enthält Event-ID, Payment-ID und eine zufällige UUID, bleibt beim
erneuten Aufruf desselben Versuchs stabil und ist für neue Versuche verschieden.
`custom` signiert diese Referenz mit dem Django-`SECRET_KEY` und eigenem Salt.
Der signierte Wert wird ohne Ablaufdatum geprüft, damit späte IPNs funktionieren.
Der `SECRET_KEY` muss dafür erhalten bleiben (bei Rotation passende
`SECRET_KEY_FALLBACKS` vorhalten). Eine Änderung an einem Redirectparameter
kann keine Zahlung bestätigen: Empfänger, Referenzen, Währung und Betrag werden
serverseitig erneut geprüft.

Browser-Rückkehr und Abbruch verwenden eine separat signierte Referenz. Die
Rückkehr zeigt eine Warteseite und fragt den Zahlungsstatus alle zwei Sekunden ab. Bei Bestätigung öffnet sich die Bestellseite; nach 60 Sekunden ist sie per Knopf erreichbar. Ohne JavaScript wird die Warteseite bis zu 60 Sekunden lang alle fünf Sekunden neu geladen. Die Rückkehr bestätigt **niemals** selbst die Zahlung.
Solange das IPN fehlt, erscheint ein Wartehinweis. Ein Abbruch setzt einen noch
offenen Versuch per `payment.fail(send_mail=False)` auf fehlgeschlagen. Danach
kann pretix einen neuen Versuch oder Zahlartwechsel anbieten. Ein späteres
verifiziertes Completed-IPN wird trotzdem erfasst. Bereits bestätigte Zahlungen
werden durch den Abbruch nicht verändert. Der pretix-Abbruchknopf ist auch bei
wartenden Zahlungen erlaubt; ein tatsächlicher Geldtransfer wird dadurch nicht
bei PayPal gestoppt. Vor einem erneuten Versuch im Zweifel das Konto prüfen.

Alle URLs entstehen mit `pretix.multidomain.urlreverse.eventreverse_absolute()`
(dem aktuellen Nachfolger von `build_absolute_uri`). Sie berücksichtigen eigene
Veranstalter- und Veranstaltungsdomains. Das im Auftrag erwähnte Modul
`pretix.multidomain.urlresolvers` existiert in 2026.9.1 nicht.

## IPN-Verarbeitung

Der CSRF-befreite Endpunkt akzeptiert nur POST. Leere Request-Bodies erhalten
HTTP 400, Bodies über 64 KiB HTTP 413, jeweils ohne ausgehende PayPal-Anfrage.
Vor jeder ausgehenden Anfrage und vor eigenen Datenbank-Schreibzugriffen
werden Body und Zeichensatz dekodiert und die `custom`-Signatur mit `IPN_SALT`
lokal geprüft. Event und Zahlungsversuch müssen passen; die gespeicherte
`invoice`, die signierte `invoice` und das IPN-Feld `invoice` müssen identisch
sein. Ein fehlender, gefälschter oder unpassender Bezug sowie fehlerhafte Bodies
werden mit HTTP 200 `Ignored` verworfen: ohne PayPal-Anfrage und ohne LogEntry
an Bestellung oder Event. Es gibt nur eine allgemeine `logger.warning` ohne
personenbezogene Daten. Einen Fallback allein anhand von `invoice` gibt es nicht.

Erst nach dieser Prüfung werden die unveränderten Requestbytes
mit vorangestelltem `cmd=_notify-validate&` an den eingestellten
`ipnpb.paypal.com`- bzw. `ipnpb.sandbox.paypal.com`-Host geschickt. TLS-Prüfung
bleibt aktiv, Redirects werden nicht verfolgt, Connect-/Read-Timeout sind 5/30
Sekunden, ein eigener User-Agent wird gesendet. Nur HTTP 200 mit `VERIFIED`
(abgesehen von äußerem Whitespace) erlaubt weitere Verarbeitung. `INVALID`
führt zur Ablehnung. Bei gültigem Bezug wird `PayPal returned INVALID`
höchstens einmal je Zahlung innerhalb von zehn Minuten im Bestell-Log erfasst.
Die Prüfung nutzt eine Zahlungssperre und das vorhandene Log; sie funktioniert
auch ohne Cache und über mehrere Worker mit Datenbank-Zeilensperren hinweg.
Sie begrenzt die Logeinträge, nicht die PayPal-Anfragen mit gültigem Token.
Das Absenderfeld `test_ipn` bestimmt niemals den Host;
`test_ipn=1` im Live-Modus wird abgewiesen.

Der Decoder berücksichtigt das IPN-Feld `charset`, einschließlich Prozent-
Escapes in diesem Zeichensatz. Unbekannte Zeichensätze, ungültige Bytes und
mehrdeutige doppelte Felder werden abgewiesen. Geprüft werden zusätzlich:

- Signiertes `custom`, gespeicherte `invoice`, Event und Provider.
- `receiver_email` oder ersatzweise `business`, ohne Beachtung von Groß- und
  Kleinschreibung. Sind beide vorhanden, müssen beide stimmen.
- `mc_currency` exakt gegen die Eventwährung; `mc_gross` als endlicher Decimal
  exakt gegen den Zahlungsbetrag einschließlich Gebühr.
- Vorhandene und einmalig einer Zahlung zugeordnete `txn_id`.

Completed ruft `payment.confirm()` auf. Nach pretix-Muster bleibt ein erfasster
Zahlungseingang bei einer `QuotaExceededException` (einschließlich verweigerter
später Zahlung) erhalten. Die Bestellung wird nicht zwangsweise freigegeben;
ein eigenes Bestell-Log und ein hervorgehobener Verwaltungshinweis verlangen
manuelle Prüfung. Pending speichert `pending_reason` und bleibt offen.
Denied/Failed/Voided/Expired rufen `payment.fail()` auf. Späte Pending- oder
Fehlermeldungen setzen eine bestätigte Zahlung nicht zurück.

Refunded/Reversed verwenden `payment.create_external_refund()`, wie bei extern
festgestellten Erstattungen in pretix. Hier gilt die notwendige Ausnahme vom
positiven Zahlungsbetrag: `mc_gross` muss negativ sein; der Absolutbetrag darf
höchstens dem ursprünglichen Betrag entsprechen. Teil-Erstattungen sind
zulässig. `parent_txn_id` muss auf die ursprüngliche bestätigte Transaktion
zeigen. Bereits erfasste Erstattungen werden in der Summenprüfung berücksichtigt;
auch ein Wechsel von Reversed zu Refunded legt dieselbe Erstattung nicht doppelt an;
Übererstattungen werden zur manuellen Klärung abgewiesen. Diese externen
Erstattungen sind keine automatisch vom Plugin ausgelösten Rückzahlungen.
Canceled_Reversal wird sichtbar protokolliert und verändert keine Erstattung;
die finanzielle Abstimmung erfolgt manuell.

`PayPalTransaction` und Migration `0001_initial` sichern eine global eindeutige
Transaktions-ID und die bereits verarbeiteten Statusmeldungen. Verarbeitung,
Bestell-/Zahlungssperre und Statusmerker liegen in einer Datenbanktransaktion.
Die Unique-Constraint schützt auch konkurrierende Ansprüche verschiedener
Zahlungen; Transaktionsfehler werden zurückgerollt. Für dieselbe Zahlung kann
nicht unbemerkt eine zweite ursprüngliche Transaktion zugeordnet werden.

Permanente Ablehnungen und Duplikate erhalten HTTP 200. Verifikations-Timeouts,
Verbindungsfehler und Datenbankfehler erhalten 503; unerwartete HTTP- oder
Verifikationsantworten 502, damit PayPal erneut zustellen kann. Noch nicht
zugestellte oder abgeschlossene Ursprungstransaktionen bei Erstattungen erhalten ebenfalls 503.
Ablehnungen nach erfolgreicher lokaler Referenzprüfung werden im Bestell-Log
erfasst. Ungültige lokale Bezüge erzeugen weder Bestell- noch Event-Logeinträge.
Die Logs speichern keine vollen
IPNs oder signierten Rückkehr-URLs. Zahler-E-Mail und Status stehen in den
Zahlungsdetails; Templates maskieren HTML. Die normale pretix-Datenlöschung
entfernt Zahlungsinformationen und die Daten der eigenen Log-Typen.

## Entwicklung und Nachweise

Die vorhandene Umgebung wird offline genutzt:

```sh
.venv/bin/pip install --no-deps --no-build-isolation -e .
.venv/bin/python tools/compile_translations.py
.venv/bin/python -m pytest
```

Englisch ist die Quellsprache. Deutsches `.po` und kompiliertes `.mo` werden
mitgeliefert, ebenso Templates und Migrationen. Nach Änderungen am Katalog
vor dem Paketbau das obige Kompilierungsskript ausführen; es nutzt Babel aus
der pretix-Installation.

Tests verwenden `pretix.testutils.settings` (SQLite, Locmem-Mail,
deaktiviertes Celery/Redis, wie dort deaktivierte Core-Migrationen), echte
pretix-Modelle, die normalen Multidomain-URLkonfigurationen und HTTP-Mocks.
Die Pluginmigration wird zusätzlich separat tatsächlich auf dem Testschema
ausgeführt und mit dem Modellzustand verglichen. Alle HTTP-Aufrufe über
`requests` sind in Tests abgefangen. Es werden nur fiktive Daten verwendet.
Die installierte Distribution enthält die pretix-Testhilfen, aber keine
vollständige pretix-Testsuite; diese wird daher nicht als ausgeführt behauptet.

## Grenzen der lokalen Prüfung

Belegt werden das Verhalten gegen die lokal installierten Quellen von pretix
2026.9.1 und die automatisierten Tests unter Python 3.11. Es erfolgten weder
Netzaufrufe noch Serverinstallation, echte PayPal-Sandbox-/Live-Zahlungen oder
ein Test unter Python 3.13. Kontofreigaben, Unterstützung des alten Standard-
Verfahrens für konkrete Konten (insbesondere Privatkonten), IPN-Einstellungen,
PayPal-Zustellverhalten und die Erreichbarkeit produktiver Domains müssen später
in der Zielumgebung geprüft werden. SQLite belegt die Unique-Constraint, aber
keine konkurrierenden PostgreSQL-Zeilensperren unter Last. Das Plugin benutzt
hier dieselben `select_for_update(of=OF_SELF)`-Mechanismen wie pretix. Ein
Canceled_Reversal erfordert bewusst manuelle Abstimmung.

Zusätzliche E-Mail-Adressen desselben PayPal-Kontos können in den Zahlungseinstellungen hinterlegt werden. PayPal kann die primäre Kontoadresse als IPN-Empfänger senden.


## Website-Rückkehr (1.4.0)

Andere Plugins können `pretix_paypal_standard.payment.website_start_url(payment)`
für einen noch nicht gestarteten `paypal_standard`-Zahlungsversuch aufrufen.
Die absolute URL enthält eine eigene signierte Referenz auf Veranstaltung und
Zahlung. Sie ist vertraulich zu behandeln. Ohne konfiguriertes Website-Ziel
oder bei ungeeignetem Zahlungsversuch liefert die Funktion `None`.
Der GET-Aufruf startet die Zahlung direkt bei PayPal; die Veranstaltung muss
veröffentlicht und die Bestellung nach den normalen pretix-Regeln zahlbar sein.

Das Ziel kommt ausschließlich aus dem Django-Setting
`PAYPAL_STANDARD_WEBSITE_ORDER_URLS` (Veranstalter-Slug → URL-Vorlage).
Der Standard ist:

```python
PAYPAL_STANDARD_WEBSITE_ORDER_URLS = {
    'maiexpress': 'https://maiexpress.de/mitglieder/bestellung/{event}/{code}',
}
```

Ein leeres Dictionary deaktiviert die Funktion. Nur HTTPS-Ziele ohne
Benutzerinformationen werden akzeptiert. `{event}` und `{code}` werden als
URL-kodierte Werte eingesetzt. Request-Host, Query und Referer bestimmen das
Ziel niemals. Bei fehlendem Ziel ist die Startansicht nicht verfügbar (404).

Website-Starts speichern `website: True` in den Zahlungsinformationen.
Spätere PayPal-Versuche derselben Bestellung erben diesen Vermerk, auch beim
Start im Shop. Die Rückkehr führt dann sofort zur Website-Bestellseite mit
`?zahlung=paypal`; die Website wartet selbst auf die IPN-Bestätigung.
Ein Abbruch führt mit `?zahlung=abgebrochen` zurück (bei bereits bezahlter
Zahlung mit `?zahlung=paypal`), ohne eine Shop-Nachricht zu hinterlassen.
Ein nicht möglicher Start führt mit `?zahlung=nicht-moeglich` zurück und
verändert keine Zahlungsdaten. Rückkehr und Abbruch bestätigen keine Zahlung.
Ohne Website-Vermerk oder gültiges Ziel bleibt der bisherige Shop-Ablauf bestehen.
