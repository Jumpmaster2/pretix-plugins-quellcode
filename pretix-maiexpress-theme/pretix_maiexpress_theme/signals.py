from . import __version__
from django.dispatch import receiver
from django.templatetags.static import static
from django.utils.html import format_html

from pretix.base.models import OrderPosition
from pretix.base.signals import layout_text_variables, order_placed
from pretix.presale.signals import global_html_head, question_form_fields_overrides
from pretix.presale.style import register_fonts

ORGANIZER = 'maiexpress'
VERSION = __version__


# Gilt fuer alle Shopseiten des Organizers maiexpress (auch Kundenkonto und Anmeldung),
# unabhaengig davon, ob das Plugin bei einer Veranstaltung aktiviert ist. Andere Organizer bleiben unberuehrt.
@receiver(global_html_head, dispatch_uid='maiexpress_theme_html_head')
def html_head(sender, request=None, **kwargs):
    organizer = getattr(request, 'organizer', None)
    if not organizer or organizer.slug != ORGANIZER:
        return ''
    try:
        href = static('pretix_maiexpress_theme/theme.css')
        script = static('pretix_maiexpress_theme/logout.js')
    except ValueError:
        # Datei fehlt im Manifest (collectstatic vergessen): Shop nie deswegen stoeren.
        return ''
    return format_html(
        '<link rel="stylesheet" type="text/css" href="{}?v={}">'
        '<script src="{}?v={}" defer></script>',
        href, VERSION, script, VERSION,
    )


# Schrift der Website fuer die PDF-Fahrkarten. Bewusst als globales Signal: pretix registriert PDF-Schriften
# nur einmal pro Prozess, mit dem Event-Signal fehlte sie, wenn zuerst ein anderer Organizer druckt.
# pdf_only: taucht nicht in der Schriftauswahl fuer Shopseiten auf.
FONT_DIR = 'pretix_maiexpress_theme/fonts/SpaceGrotesk-'


def _font(cut):
    return {'truetype': f'{FONT_DIR}{cut}.ttf', 'woff2': f'{FONT_DIR}{cut}.woff2'}


@receiver(register_fonts, dispatch_uid='maiexpress_theme_fonts')
def fonts(sender, **kwargs):
    return {
        'Space Grotesk': {'regular': _font('Regular'), 'bold': _font('Bold'), 'pdf_only': True},
        'Space Grotesk Medium': {'regular': _font('Medium'), 'bold': _font('Bold'), 'pdf_only': True},
    }


# Datumsangaben wie auf der Fahrkarte der Website (src/lib/dates.ts: stubParts, eventWhen).
WOCHENTAGE = ['Mo.', 'Di.', 'Mi.', 'Do.', 'Fr.', 'Sa.', 'So.']
MONATE = ['Januar', 'Februar', 'März', 'April', 'Mai', 'Juni', 'Juli', 'August', 'September', 'Oktober',
          'November', 'Dezember']
MONATE_KURZ = ['JAN', 'FEB', 'MÄRZ', 'APR', 'MAI', 'JUNI', 'JULI', 'AUG', 'SEPT', 'OKT', 'NOV', 'DEZ']


def _local(ev, dt):
    return dt.astimezone(ev.timezone)


def _tag(d):
    return f'{WOCHENTAGE[d.weekday()]} {d.day}. {MONATE[d.month - 1]}'


def abfahrt(order, ev):
    """z. B. "Fr. 30. April 2027, 16:00 Uhr" oder "Fr. 5. Februar bis So. 7. Februar 2027"."""
    settings = order.event.settings
    start = _local(ev, ev.date_from)
    end = _local(ev, ev.date_to) if ev.date_to and settings.show_date_to else None
    all_day = not settings.show_times
    if end and end.date() != start.date():
        if end.year != start.year:
            return f'{_tag(start)} {start.year} bis {_tag(end)} {end.year}'
        return f'{_tag(start)} bis {_tag(end)} {end.year}'
    text = f'{_tag(start)} {start.year}'
    if all_day:
        return text
    if end:
        return f'{text}, {start:%H:%M} bis {end:%H:%M} Uhr'
    return f'{text}, {start:%H:%M} Uhr'


def halt(ev):
    return ', '.join(line.strip() for line in str(ev.location or '').splitlines() if line.strip())


def _label(text, condition):
    return text if condition else ''


@receiver(layout_text_variables, dispatch_uid='maiexpress_theme_layout_variables')
def layout_variables(sender, **kwargs):
    return {
        'maiexpress_kartenart': {
            'label': 'Mai Express: Fahrkarte oder Bestellung',
            'editor_sample': 'FAHRKARTE',
            'evaluate': lambda op, order, ev: 'FAHRKARTE' if op.item.admission else 'BESTELLUNG',
        },
        'maiexpress_abfahrt': {
            'label': 'Mai Express: Abfahrt (wie auf der Website)',
            'editor_sample': 'Fr. 30. April 2027, 16:00 Uhr',
            'evaluate': lambda op, order, ev: abfahrt(order, ev),
        },
        'maiexpress_tag': {
            'label': 'Mai Express: Tag (05)',
            'editor_sample': '30',
            'evaluate': lambda op, order, ev: f'{_local(ev, ev.date_from).day:02d}',
        },
        'maiexpress_monat': {
            'label': 'Mai Express: Monat kurz (FEB)',
            'editor_sample': 'APR',
            'evaluate': lambda op, order, ev: MONATE_KURZ[_local(ev, ev.date_from).month - 1],
        },
        'maiexpress_jahr': {
            'label': 'Mai Express: Jahr',
            'editor_sample': '2027',
            'evaluate': lambda op, order, ev: str(_local(ev, ev.date_from).year),
        },
        'maiexpress_halt': {
            'label': 'Mai Express: Halt (Ort in einer Zeile)',
            'editor_sample': 'Langendorfer Hof 1, 52249 Eschweiler',
            'evaluate': lambda op, order, ev: halt(ev),
        },
        # Beschriftungen, die nur erscheinen, wenn es einen Wert gibt (sonst bleibt die Zeile leer).
        'maiexpress_halt_label': {
            'label': 'Mai Express: Beschriftung HALT (nur mit Ort)',
            'editor_sample': 'HALT',
            'evaluate': lambda op, order, ev: _label('HALT', halt(ev)),
        },
        'maiexpress_fahrgast_label': {
            'label': 'Mai Express: Beschriftung FAHRGAST (nur mit Name)',
            'editor_sample': 'FAHRGAST',
            'evaluate': lambda op, order, ev: _label(
                'FAHRGAST', op.attendee_name or (op.addon_to.attendee_name if op.addon_to else '')
            ),
        },
    }


# Bestellungen ueber die API (Mai-Express-App) merken sich nicht, dass die Adresse des Kundenkontos schon bestaetigt
# ist; der Shop selbst tut das (pretix.base.services.orders). Sonst verlangt der Ticket-Download erst den Klick
# auf den Link in der Bestellmail.
@receiver(order_placed, dispatch_uid='maiexpress_theme_verified_customer')
def verified_customer(sender, order=None, **kwargs):
    customer = order.customer
    if (
        sender.organizer.slug == ORGANIZER and customer and customer.is_verified and not order.email_known_to_work
        and (order.email or '').lower() == (customer.email or '').lower() != ''
    ):
        order.email_known_to_work = True
        order.save(update_fields=['email_known_to_work'])


@receiver(question_form_fields_overrides, dispatch_uid='maiexpress_locked_answers')
def locked_answers(sender, position, request, **kwargs):
    if sender.organizer.slug != ORGANIZER or not isinstance(position, OrderPosition) or position.item.admission:
        return {}
    return {answer.question.identifier: {'disabled': True} for answer in position.answers.select_related('question')}
