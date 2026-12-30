from . import __version__
from pretix.base.plugins import PLUGIN_LEVEL_ORGANIZER, PluginConfig

ORGANIZER = 'maiexpress'


class MaiexpressThemeApp(PluginConfig):
    name = 'pretix_maiexpress_theme'
    verbose_name = 'Mai Express Design'

    class PretixPluginMeta:
        name = 'Mai Express Design'
        author = 'Mai Express'
        version = __version__
        category = 'CUSTOMIZATION'
        # Auf Organizer-Ebene aktiv: gilt damit fuer alle (auch kuenftige) Veranstaltungen von maiexpress.
        level = PLUGIN_LEVEL_ORGANIZER
        visible = False
        description = (
            'Schriften, Farben und Formen der Website maiexpress.de im Ticketshop und auf den PDF-Fahrkarten '
            '(nur Organizer maiexpress).'
        )

    def is_available(self, organizer):
        return organizer.slug == ORGANIZER

    def ready(self):
        from . import signals  # NOQA
