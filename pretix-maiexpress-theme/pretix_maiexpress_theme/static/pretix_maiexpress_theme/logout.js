// "Abmelden" im Ticketshop meldet auch von der Website ab. Die Website-Abmeldung (/auth/logout) meldet
// danach im Shop ab (Bild auf /abgemeldet). Im Overlay der Website wechselt das ganze Fenster (target _top).
(function () {
  var SITE_LOGOUT = 'https://maiexpress.de/auth/logout';
  function rewrite() {
    var links = document.querySelectorAll('a[href*="/account/logout"]');
    for (var i = 0; i < links.length; i++) {
      links[i].href = SITE_LOGOUT;
      links[i].target = '_top';
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', rewrite);
  else rewrite();
})();
