// Key event tracking for GA4 (gtag is loaded in BaseHead / BaseLayout). Delegated listeners, no per-page edits.
// Events: ebay_outbound_click (eBay affiliate links on /deals), cta_click (marketplace "Book Now" / contact links).
// leadscaptain_popup_* events are sent by BlogLeadscaptainPopup.astro and are not duplicated here.
(function () {
  window.dataLayer = window.dataLayer || [];
  function gtag() { window.dataLayer.push(arguments); }
  function send(name, params) {
    try { gtag('event', name, params || {}); } catch (e) {}
  }
  var path = location.pathname;
  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest && e.target.closest('a[href]');
    if (!a) return;
    var href = a.getAttribute('href') || '';
    var host = '';
    try { host = new URL(a.href, location.href).hostname; } catch (err) {}
    if (/(^|\.)ebay\.[a-z.]+$/.test(host) || a.classList.contains('deals-button')) {
      send('ebay_outbound_click', { link_url: a.href, link_domain: host, page_path: path });
    } else if (/^\/contact\/?(\?|#|$)/.test(href)) {
      var service = '';
      try { service = new URL(a.href, location.href).searchParams.get('service') || ''; } catch (err) {}
      send('cta_click', { cta_target: href, service: service, page_path: path });
    }
  }, true);
})();
