(() => {
    const page = document.getElementById('paypal-wait');
    const deadline = Date.now() + Math.max(0, 60 - Number(page.dataset.elapsed)) * 1000;
    const stop = () => {
        document.getElementById('paypal-spinner').hidden = true;
        document.getElementById('paypal-waiting').hidden = true;
        document.getElementById('paypal-timeout').hidden = false;
    };
    if (Date.now() >= deadline) { stop(); return; }
    const timer = setTimeout(stop, deadline - Date.now());
    const poll = async () => {
        if (Date.now() >= deadline) return;
        try {
            const response = await fetch(page.dataset.statusUrl, {cache: 'no-store'});
            const data = await response.json();
            if (Date.now() < deadline && (data.status === 'paid' || data.status === 'failed')) {
                clearTimeout(timer);
                window.location.assign(page.dataset.orderUrl);
                return;
            }
        } catch (_) { /* Retry until the deadline. */ }
        if (Date.now() < deadline) setTimeout(poll, 2000);
    };
    setTimeout(poll, 2000);
})();
