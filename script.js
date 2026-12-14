// --- FONCTIONS COMMUNES ---

let selectedRouteFilters = new Set();
let currentFilteredStopId = null;
const INITIAL_SCHEDULES_LIMIT = 8;
const MAX_VISIBLE_SCHEDULES = 25;
let visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;

function renderStopBadges(routes, interactive = false) {
    if (!Array.isArray(routes) || routes.length === 0) return '';
    return `<span class="stop-badges">` +
        routes.map(r => {
            const label = r.route_short_name || '';
            const bg = r.route_color ? `#${r.route_color}` : '#e36c0a';
            const fg = r.route_text_color ? `#${r.route_text_color}` : '#ffffff';
            if (interactive) {
                const safeLabel = label.replace(/'/g, "\\'");
                return `<span class="badge filter-badge" data-route="${label}" onclick="toggleRouteFilter('${safeLabel}')" style="background-color: ${bg}; color: ${fg};" title="Filtrer la ligne ${label}">${label}</span>`;
            }
            return `<span class="badge" style="background-color: ${bg}; color: ${fg};">${label}</span>`;
        }).join('') +
        `</span>`;
}

window.toggleRouteFilter = function(routeName) {
    if (selectedRouteFilters.has(routeName)) {
        selectedRouteFilters.delete(routeName);
    } else {
        selectedRouteFilters.add(routeName);
    }
    visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;
    applyRouteFilter();
};

window.showMoreSchedules = function() {
    visibleSchedulesLimit = Math.min(MAX_VISIBLE_SCHEDULES, visibleSchedulesLimit + 10);
    applyRouteFilter();
};

function applyRouteFilter() {
    const hasFilter = selectedRouteFilters.size > 0;
    const isDisplay = document.body.dataset.page === 'display';
    const limit = isDisplay ? MAX_VISIBLE_SCHEDULES : visibleSchedulesLimit;

    document.querySelectorAll('#stop-schedule-container .badge.filter-badge, #display-stop-badges .badge.filter-badge').forEach(badge => {
        const route = badge.dataset.route;
        if (!hasFilter) {
            badge.classList.remove('is-selected', 'is-dimmed');
        } else if (selectedRouteFilters.has(route)) {
            badge.classList.add('is-selected');
            badge.classList.remove('is-dimmed');
        } else {
            badge.classList.remove('is-selected');
            badge.classList.add('is-dimmed');
        }
    });

    const tbody = document.querySelector('#stop-schedule-container .arrival-table tbody, #schedules-body');
    if (!tbody) return;

    const rows = tbody.querySelectorAll('tr[data-route]');
    if (rows.length === 0) return;

    let totalMatching = 0;
    let visibleCount = 0;
    rows.forEach(row => {
        const match = !hasFilter || selectedRouteFilters.has(row.dataset.route);
        if (match && totalMatching < MAX_VISIBLE_SCHEDULES) {
            totalMatching++;
            if (visibleCount < limit) {
                row.style.display = '';
                visibleCount++;
            } else {
                row.style.display = 'none';
            }
        } else {
            row.style.display = 'none';
        }
    });

    let emptyRow = tbody.querySelector('.filter-empty-row');
    if (visibleCount === 0) {
        if (!emptyRow) {
            emptyRow = document.createElement('tr');
            emptyRow.className = 'filter-empty-row';
            emptyRow.innerHTML = '<td colspan="3" style="text-align: center; color: var(--text-muted); padding: 24px;">Aucun passage prévu pour les lignes sélectionnées.</td>';
            tbody.appendChild(emptyRow);
        }
    } else if (emptyRow) {
        emptyRow.remove();
    }

    const moreContainer = document.getElementById('schedules-more-container');
    if (moreContainer) {
        const remaining = totalMatching - visibleCount;
        moreContainer.innerHTML = (!isDisplay && remaining > 0)
            ? `<button type="button" class="btn-load-more" onclick="showMoreSchedules()">Voir plus (${remaining})</button>`
            : '';
    }

    const linesParam = hasFilter ? Array.from(selectedRouteFilters).join(',') : null;
    if (isDisplay) {
        updateURLParam('lines', linesParam);
    } else {
        const displayBtn = document.querySelector('.btn-display-icon');
        if (displayBtn && currentFilteredStopId) {
            const baseHref = `/display/${currentFilteredStopId}`;
            displayBtn.href = linesParam ? `${baseHref}?lines=${encodeURIComponent(linesParam)}` : baseHref;
        }
    }
}

function isImminent(arrivalTime) {
    const diffSec = arrivalTime - (Date.now() / 1000);
    return diffSec >= -60 && diffSec < 120;
}

function formatTime(timestamp) {
    const date = new Date(timestamp * 1000);
    return date.toLocaleTimeString('fr-FR', { hour: '2-digit', minute: '2-digit' });
}

function renderDelayBadge(delaySeconds) {
    const mins = Math.round((delaySeconds || 0) / 60);
    if (mins <= 0) return '';
    let level = 'delay-low';
    if (mins >= 6) level = 'delay-high';
    else if (mins >= 3) level = 'delay-medium';
    const clockIcon = `<svg class="delay-icon" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg>`;
    return `<span class="delay-pill ${level}" title="${mins} min de retard">${clockIcon}<span>+${mins}</span></span>`;
}

function renderSkeleton(lines = 4) {
    return `<div class="skeleton-list">${'<div class="skeleton-line"></div>'.repeat(lines)}</div>`;
}

async function fetchStopRoutes(stopId) {
    if (!stopId) return [];
    try {
        const res = await fetch(`/api/stop_routes/${encodeURIComponent(stopId)}`);
        if (!res.ok) return [];
        const data = await res.json();
        return Array.isArray(data) ? data : [];
    } catch (e) {
        console.error("Erreur de chargement des lignes de l'arrêt", e);
        return [];
    }
}

function initPWA() {
    if ('serviceWorker' in navigator) {
        window.addEventListener('load', () => {
            navigator.serviceWorker.register('/sw.js')
                .then(reg => console.log('PWA Service Worker enregistré !'))
                .catch(err => console.error('Erreur PWA :', err));
        });
    }
}

// Point d'entrée principal
document.addEventListener("DOMContentLoaded", () => {
    initPWA();
    injectTimelineModal();
    
    const page = document.body.dataset.page;
    if (page === "index") {
        initIndex();
    } else if (page === "display") {
        initDisplay();
    }
});


// ==========================================
// --- LOGIQUE SPECIFIQUE : INDEX ---
// ==========================================

let allAlerts = [];
let selectedAlertFilters = new Set();
let currentStopRouteNames = new Set();
const INITIAL_ALERTS_LIMIT = 6;
let visibleAlertsLimit = INITIAL_ALERTS_LIMIT;

function updateURLParam(key, value) {
    const url = new URL(window.location);
    if (value) url.searchParams.set(key, value);
    else url.searchParams.delete(key);
    window.history.replaceState({}, '', url);
}

function renderAlertFilterBadges() {
    const badgesContainer = document.getElementById('alert-filter-badges');
    if (!badgesContainer) return;

    if (!Array.isArray(allAlerts) || allAlerts.length === 0) {
        badgesContainer.innerHTML = '';
        return;
    }

    const routeMap = new Map();
    allAlerts.forEach(alert => {
        const name = alert.route_name || 'Global';
        if (!routeMap.has(name)) {
            routeMap.set(name, {
                route_name: name,
                route_color: alert.route_color || 'e36c0a',
                route_text_color: alert.route_text_color || 'ffffff',
                count: 0
            });
        }
        routeMap.get(name).count += 1;
    });

    const routes = Array.from(routeMap.values()).sort((a, b) => {
        if (a.route_name === 'Global') return -1;
        if (b.route_name === 'Global') return 1;
        return a.route_name.localeCompare(b.route_name, 'fr', { numeric: true });
    });

    const hasFilter = selectedAlertFilters.size > 0;
    badgesContainer.innerHTML = `<span class="stop-badges">` +
        routes.map(r => {
            const safeName = r.route_name.replace(/'/g, "\\'");
            const countSuffix = r.count > 1 ? `<span class="badge-count">${r.count}</span>` : '';
            let stateClass = '';
            if (hasFilter) {
                stateClass = selectedAlertFilters.has(r.route_name) ? ' is-selected' : ' is-dimmed';
            }
            return `<span class="badge filter-badge alert-filter-badge${stateClass}" data-alert-route="${r.route_name}" onclick="toggleAlertFilter('${safeName}')" style="background-color: #${r.route_color}; color: #${r.route_text_color};" title="Filtrer les infos ${r.route_name}">${r.route_name}${countSuffix}</span>`;
        }).join('') +
        `</span>`;
}

window.toggleAlertFilter = function(routeName) {
    if (selectedAlertFilters.has(routeName)) {
        selectedAlertFilters.delete(routeName);
    } else {
        selectedAlertFilters.add(routeName);
    }
    visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
    renderAlertFilterBadges();
    window.filterAlerts();
};

window.showMoreAlerts = function() {
    visibleAlertsLimit += 10;
    window.filterAlerts();
};

function renderAlerts(alertsToRender) {
    const alertsDiv = document.getElementById('alerts-container');
    alertsDiv.innerHTML = '';
    
    if (alertsToRender.length === 0) {
        const isFiltering = selectedAlertFilters.size > 0;
        const message = isFiltering ? "Aucune info-trafic pour cette sélection." : "Aucune alerte en cours sur le réseau.";
        alertsDiv.innerHTML = `<p style="color: var(--text-muted);">${message}</p>`;
        return;
    }

    const slice = alertsToRender.slice(0, visibleAlertsLimit);
    slice.forEach((alert, i) => {
        const bgColor = `#${alert.route_color}`;
        const textColor = `#${alert.route_text_color}`;
        const alertIdx = alert._idx !== undefined ? alert._idx : i;
        alertsDiv.innerHTML += `
            <details data-alert-idx="${alertIdx}">
                <summary>
                    <div>
                        <span class="badge" style="background-color: ${bgColor}; color: ${textColor};">${alert.route_name}</span>
                        <span>${alert.header}</span>
                    </div>
                </summary>
                <div class="details-content" style="font-size: 0.9em;">
                    ${alert.description}
                </div>
            </details>
        `;
    });

    const remaining = alertsToRender.length - slice.length;
    if (remaining > 0) {
        alertsDiv.innerHTML += `
            <button type="button" class="btn-load-more" onclick="showMoreAlerts()">
                Voir plus (${remaining})
            </button>
        `;
    }
}

function getFilteredAlertsList() {
    if (selectedAlertFilters.size === 0) return allAlerts;
    return allAlerts.filter(alert => {
        const routeName = alert.route_name || 'Global';
        return selectedAlertFilters.has(routeName);
    });
}

function updateDisplayAlertsUI(filteredAlerts) {
    const tickerEl = document.getElementById('display-alerts-ticker');
    const trackEl = document.getElementById('display-alerts-ticker-track');
    const floatingBtn = document.getElementById('btn-floating-alerts');
    if (!tickerEl || !trackEl || !floatingBtn) return;

    if (filteredAlerts.length === 0) {
        tickerEl.style.display = 'none';
        trackEl.innerHTML = '';
        floatingBtn.style.display = 'inline-flex';
        return;
    }

    floatingBtn.style.display = 'none';
    tickerEl.style.display = 'flex';

    const itemsHtml = filteredAlerts.map((alert, i) => {
        const alertIdx = alert._idx !== undefined ? alert._idx : i;
        const bgColor = `#${alert.route_color || 'e36c0a'}`;
        const textColor = `#${alert.route_text_color || 'ffffff'}`;
        return `
            <button type="button" class="alerts-ticker-item" onclick="openDisplayAlertItem(${alertIdx})">
                <span class="badge" style="background-color: ${bgColor}; color: ${textColor};">${alert.route_name}</span>
                <span class="alerts-ticker-text">${alert.header}</span>
            </button>
        `;
    }).join('<span class="alerts-ticker-sep" aria-hidden="true">•</span>');

    trackEl.innerHTML = `
        <div class="alerts-ticker-group">${itemsHtml}<span class="alerts-ticker-sep" aria-hidden="true">•</span></div>
        <div class="alerts-ticker-group" aria-hidden="true">${itemsHtml}<span class="alerts-ticker-sep">•</span></div>
    `;

    const totalChars = filteredAlerts.reduce((acc, a) => acc + (a.header ? a.header.length : 20) + 8, 0);
    const duration = Math.max(14, Math.round(totalChars * 0.22));
    trackEl.style.animationDuration = `${duration}s`;
}

window.openDisplayAlertItem = function(alertIdx) {
    const filtered = getFilteredAlertsList();
    const pos = filtered.findIndex(a => a._idx === alertIdx);
    if (pos !== -1 && pos >= visibleAlertsLimit) {
        visibleAlertsLimit = pos + 1;
        renderAlerts(filtered);
    }

    window.openDisplayAlertsDrawer();

    const target = document.querySelector(`#alerts-container details[data-alert-idx="${alertIdx}"]`);
    if (target) {
        target.open = true;
        target.classList.remove('is-highlighted');
        void target.offsetWidth;
        target.classList.add('is-highlighted');
        setTimeout(() => {
            target.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }, 80);
    }
};

window.filterAlerts = function() {
    const filtered = getFilteredAlertsList();
    renderAlerts(filtered);
    updateDisplayAlertsUI(filtered);
};

// --- GÉOLOCALISATION & MODALE ---

function formatNearbyDistance(distanceKm) {
    const val = parseFloat(distanceKm);
    if (Number.isNaN(val)) return `${distanceKm} km`;
    if (val < 1) {
        return `${Math.max(10, Math.round(val * 1000))} m`;
    }
    return `${val.toFixed(1)} km`;
}

window.openNearbyModal = function() {
    document.getElementById('nearby-modal').style.display = 'block';
    const resultsDiv = document.getElementById('nearby-results');
    resultsDiv.innerHTML = `
        <div class="nearby-status">
            <p>Recherche de votre position…</p>
            <small>(Veuillez accepter la demande de géolocalisation)</small>
            <small class="nearby-privacy-note">Aucune donnée n'est collectée ni conservée.</small>
        </div>
        ${renderSkeleton(6)}
    `;

    if (!navigator.geolocation) {
        resultsDiv.innerHTML = '<div class="nearby-status is-error">La géolocalisation n\'est pas supportée par votre navigateur.</div>';
        return;
    }

    navigator.geolocation.getCurrentPosition(async (position) => {
        const lat = position.coords.latitude;
        const lon = position.coords.longitude;

        try {
            const res = await fetch(`/api/nearby_stops?lat=${lat}&lon=${lon}&limit=20`);
            const stops = await res.json();

            if (!Array.isArray(stops) || stops.length === 0) {
                resultsDiv.innerHTML = '<div class="nearby-status">Aucun arrêt trouvé à proximité.</div>';
                return;
            }

            let html = '';
            stops.forEach(s => {
                const safeName = s.stop_name.replace(/'/g, "\\'");
                const badgesHtml = Array.isArray(s.routes) && s.routes.length > 0
                    ? `<div class="nearby-routes">${renderStopBadges(s.routes)}</div>`
                    : '';
                html += `
                    <div class="nearby-item" onclick="selectNearbyStop('${s.stop_id}', '${safeName}')">
                        <div class="nearby-item-main">
                            <span class="nearby-name">${s.stop_name}</span>
                            ${badgesHtml}
                        </div>
                        <div class="nearby-item-right">
                            <span class="nearby-distance">${formatNearbyDistance(s.distance)}</span>
                            <svg class="nearby-chevron" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                                <polyline points="9 18 15 12 9 6"></polyline>
                            </svg>
                        </div>
                    </div>
                `;
            });
            resultsDiv.innerHTML = html;

        } catch (e) {
            resultsDiv.innerHTML = '<div class="nearby-status is-error">Erreur lors de la recherche des arrêts.</div>';
        }
    }, (error) => {
        resultsDiv.innerHTML = `<div class="nearby-status is-error">Erreur de géolocalisation : ${error.message}</div>`;
    }, { timeout: 10000 });
};

window.closeNearbyModal = function() {
    document.getElementById('nearby-modal').style.display = 'none';
    const input = document.getElementById('stop-search-input');
    const titleEl = document.getElementById('selected-stop-title');
    if (input && input.value.trim() === '' && currentFilteredStopId && titleEl && titleEl.textContent) {
        showStopTitleHeader(titleEl.textContent);
    }
};

window.selectNearbyStop = function(stopId, stopName) {
    window.closeNearbyModal();
    window.selectStop(stopId, stopName);
};

// Fermer les modales si on clique à l'extérieur ou avec Échap
window.onclick = function(event) {
    const nearbyModal = document.getElementById('nearby-modal');
    const tlModal = document.getElementById('timeline-modal');
    if (event.target === nearbyModal) window.closeNearbyModal();
    if (event.target === tlModal) window.closeTimelineModal();
};

document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
        window.closeDisplayAlertsDrawer();
        const nearbyModal = document.getElementById('nearby-modal');
        if (nearbyModal && nearbyModal.style.display === 'block') {
            window.closeNearbyModal();
        }
    }
});

window.openDisplayAlertsDrawer = function() {
    if (selectedAlertFilters.size > 0 && getFilteredAlertsList().length === 0) {
        selectedAlertFilters.clear();
        visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
        renderAlertFilterBadges();
        window.filterAlerts();
    }

    const drawer = document.getElementById('display-alerts-drawer');
    const backdrop = document.getElementById('display-alerts-backdrop');
    if (!drawer || !backdrop) return;
    drawer.classList.add('is-open');
    backdrop.classList.add('is-open');
    drawer.setAttribute('aria-hidden', 'false');
};

window.toggleDisplayAlertsDrawer = function() {
    const drawer = document.getElementById('display-alerts-drawer');
    if (!drawer) return;
    if (drawer.classList.contains('is-open')) {
        window.closeDisplayAlertsDrawer();
    } else {
        window.openDisplayAlertsDrawer();
    }
};

window.closeDisplayAlertsDrawer = function() {
    const drawer = document.getElementById('display-alerts-drawer');
    const backdrop = document.getElementById('display-alerts-backdrop');
    if (!drawer || !backdrop) return;
    drawer.classList.remove('is-open');
    backdrop.classList.remove('is-open');
    drawer.setAttribute('aria-hidden', 'true');
};

function updateSearchInputActions(hasText) {
    const clearBtn = document.getElementById('clear-stop-input');
    const nearbyBtn = document.getElementById('nearby-search-btn');
    if (clearBtn) clearBtn.style.display = hasText ? 'inline-flex' : 'none';
    if (nearbyBtn) nearbyBtn.style.display = (!hasText && currentFilteredStopId) ? 'inline-flex' : 'none';
}

function showStopTitleHeader(stopName) {
    const searchBox = document.getElementById('stop-search-box');
    const header = document.getElementById('selected-stop-header');
    const titleEl = document.getElementById('selected-stop-title');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const panelSearch = document.querySelector('.panel-search');
    const logoWrap = document.getElementById('empty-state-logo-wrap');
    if (!header || !titleEl) return;

    if (logoWrap) logoWrap.style.display = 'none';
    if (searchBox) {
        searchBox.style.display = 'none';
        searchBox.classList.remove('is-reopening');
    }
    titleEl.textContent = stopName;
    header.style.display = 'flex';
    header.classList.remove('is-appearing');
    void header.offsetWidth;
    header.classList.add('is-appearing');

    if (headerSearchBtn) headerSearchBtn.style.display = 'inline-flex';
    if (panelSearch) {
        panelSearch.classList.remove('is-empty');
        panelSearch.classList.add('has-selected-stop');
    }
}

window.reopenStopSearch = function() {
    const searchBox = document.getElementById('stop-search-box');
    const header = document.getElementById('selected-stop-header');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const panelSearch = document.querySelector('.panel-search');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (header) header.style.display = 'none';
    if (headerSearchBtn) headerSearchBtn.style.display = 'none';
    if (panelSearch) panelSearch.classList.remove('has-selected-stop');
    if (list) list.style.display = 'none';

    if (searchBox) {
        searchBox.style.display = 'flex';
        searchBox.classList.remove('is-reopening');
        void searchBox.offsetWidth;
        searchBox.classList.add('is-reopening');
    }
    if (input) {
        input.value = '';
        updateSearchInputActions(false);
        input.focus();
    }
};

window.clearSearchInputText = function() {
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (input) {
        input.value = '';
        input.focus();
    }
    updateSearchInputActions(false);
    if (list) list.style.display = 'none';

    if (!currentFilteredStopId) {
        window.clearStopSelection();
    }
};

window.handleStopSearchKeydown = function(event) {
    if (event.key !== 'Escape') return;
    const input = document.getElementById('stop-search-input');
    const titleEl = document.getElementById('selected-stop-title');
    if (input && input.value !== '') {
        window.clearSearchInputText();
    } else if (currentFilteredStopId && titleEl && titleEl.textContent) {
        showStopTitleHeader(titleEl.textContent);
    }
};

// Clic ailleurs que dans la recherche -> retour automatique à l'arrêt sélectionné
document.addEventListener('click', (event) => {
    const searchBox = document.getElementById('stop-search-box');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const nearbyModal = document.getElementById('nearby-modal');
    const titleEl = document.getElementById('selected-stop-title');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');

    if (!searchBox || searchBox.style.display === 'none') return;
    if (!currentFilteredStopId || !titleEl || !titleEl.textContent) return;
    if (searchBox.contains(event.target)) return;
    if (headerSearchBtn && headerSearchBtn.contains(event.target)) return;
    if (nearbyModal && nearbyModal.style.display === 'block') return;

    if (list) list.style.display = 'none';
    if (input) input.value = '';
    updateSearchInputActions(false);
    showStopTitleHeader(titleEl.textContent);
});

window.clearStopSelection = function() {
    const searchBox = document.getElementById('stop-search-box');
    const header = document.getElementById('selected-stop-header');
    const headerSearchBtn = document.getElementById('btn-header-search');
    const panelSearch = document.querySelector('.panel-search');
    const logoWrap = document.getElementById('empty-state-logo-wrap');
    const input = document.getElementById('stop-search-input');
    const list = document.getElementById('stop-results');
    const container = document.getElementById('stop-schedule-container');

    selectedRouteFilters.clear();
    currentFilteredStopId = null;
    currentStopRouteNames.clear();

    if (header) header.style.display = 'none';
    if (headerSearchBtn) headerSearchBtn.style.display = 'none';
    if (panelSearch) {
        panelSearch.classList.remove('has-selected-stop');
        panelSearch.classList.add('is-empty');
    }
    if (logoWrap) logoWrap.style.display = 'flex';
    if (searchBox) searchBox.style.display = 'flex';
    if (input) input.value = '';
    updateSearchInputActions(false);
    if (list) list.style.display = 'none';

    selectedAlertFilters.clear();
    visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
    renderAlertFilterBadges();
    window.filterAlerts();

    updateURLParam('stop_id', null);
    updateURLParam('stop_name', null);

    if (container) {
        container.innerHTML = `
            <div id="initial-search-prompt" class="initial-search-prompt">
                <button onclick="openNearbyModal()" class="btn-display">
                    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                        <path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path>
                        <circle cx="12" cy="10" r="3"></circle>
                    </svg>
                    <span>Se localiser</span>
                </button>
                <p class="empty-state-hint">Sélectionnez un arrêt pour voir les bus à venir</p>
            </div>
        `;
    }
};

window.searchStops = async function() {
    const query = document.getElementById('stop-search-input').value;
    const list = document.getElementById('stop-results');

    updateSearchInputActions(query.length > 0);

    if (query.length < 2) {
        list.style.display = 'none';
        if (query.length === 0 && !currentFilteredStopId) {
            window.clearStopSelection();
        }
        return;
    }

    try {
        const res = await fetch(`/api/search_stops?q=${encodeURIComponent(query)}`);
        const stops = await res.json();

        if (stops.length === 0) {
            list.style.display = 'none';
            return;
        }

        list.innerHTML = '';
        stops.forEach(s => {
            const li = document.createElement('li');
            li.className = 'stop-result-item';
            li.innerHTML = `
                <span class="stop-result-name">${s.stop_name}</span>
                ${renderStopBadges(s.routes)}
            `;
            li.onclick = () => window.selectStop(s.stop_id, s.stop_name);
            list.appendChild(li);
        });
        list.style.display = 'block';
    } catch (e) { console.error(e); }
};

window.selectStop = async function(stopId, stopName) {
    const isNewStop = currentFilteredStopId !== stopId;
    if (isNewStop) {
        selectedRouteFilters.clear();
        currentFilteredStopId = stopId;
    }
    visibleSchedulesLimit = INITIAL_SCHEDULES_LIMIT;

    document.getElementById('stop-results').style.display = 'none';
    document.getElementById('stop-search-input').value = '';
    updateSearchInputActions(false);

    showStopTitleHeader(stopName);

    updateURLParam('stop_id', stopId);
    updateURLParam('stop_name', stopName);

    const container = document.getElementById('stop-schedule-container');
    container.innerHTML = renderSkeleton(4);

    try {
        const [res, stopRoutes] = await Promise.all([
            fetch(`/api/stop_schedules/${stopId}`),
            fetchStopRoutes(stopId)
        ]);
        const schedules = await res.json();

        currentStopRouteNames = new Set(
            stopRoutes
                .map(r => r.route_short_name)
                .filter(name => name && name !== 'Global')
        );
        if (isNewStop) {
            selectedAlertFilters = new Set(currentStopRouteNames);
            visibleAlertsLimit = INITIAL_ALERTS_LIMIT;
            renderAlertFilterBadges();
            window.filterAlerts();
        }

        const stopHeaderHtml = `
            <div class="selected-stop-bar">
                <div class="selected-stop-routes">
                    ${renderStopBadges(stopRoutes, true)}
                </div>
                <a href="/display/${stopId}" class="btn-display-icon" title="Mode Panneau pour ${stopName}" aria-label="Mode Panneau">
                    <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                        <rect x="3" y="4" width="18" height="16" rx="2.5"></rect>
                        <line x1="7" y1="8.5" x2="8.5" y2="8.5"></line>
                        <line x1="11.5" y1="8.5" x2="17" y2="8.5"></line>
                        <line x1="7" y1="12" x2="8.5" y2="12"></line>
                        <line x1="11.5" y1="12" x2="17" y2="12"></line>
                        <line x1="7" y1="15.5" x2="8.5" y2="15.5"></line>
                        <line x1="11.5" y1="15.5" x2="17" y2="15.5"></line>
                    </svg>
                </a>
            </div>
        `;

        if (schedules.length === 0) {
            container.innerHTML = `
                ${stopHeaderHtml}
                <p style="color: var(--text-muted); text-align: center;">Aucun bus prévu à cet arrêt dans les prochaines heures.</p>
            `;
            applyRouteFilter();
            return;
        }

        let html = `
            ${stopHeaderHtml}
            <div class="table-wrapper">
                <table class="arrival-table">
                    <thead>
                        <tr>
                            <th>Ligne</th>
                            <th>Direction</th>
                            <th style="text-align: right;">Passage</th>
                        </tr>
                    </thead>
                    <tbody>
        `;

        schedules.forEach(s => {
            const delayHtml = renderDelayBadge(s.delay);
            const imminent = isImminent(s.arrival_time);
            const safeDest = s.last_stop_name.replace(/'/g, "\\'");
            html += `
                <tr data-route="${s.route_name}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" style="cursor: pointer;" title="Suivre le bus en direct">
                    <td><span class="badge${imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span></td>
                    <td${imminent ? ' class="dest-imminent"' : ''}>${s.last_stop_name}</td>
                    <td style="text-align: right;"><span class="time-wrap">${delayHtml}<strong>${formatTime(s.arrival_time)}</strong></span></td>
                </tr>
            `;
        });

        html += '</tbody></table></div><div id="schedules-more-container"></div>';
        container.innerHTML = html;
        applyRouteFilter();
    } catch (e) { container.innerHTML = '<p style="color: red;">Erreur de chargement des horaires.</p>'; }
};

async function initDashboard() {
    const params = new URLSearchParams(window.location.search);
    try {
        const alertsRes = await fetch('/api/alerts');
        allAlerts = await alertsRes.json();
        allAlerts.forEach((a, idx) => { a._idx = idx; });
        renderAlertFilterBadges();
        window.filterAlerts(); 
    } catch (e) { 
        document.getElementById('alerts-container').innerHTML = "Erreur de chargement des alertes."; 
    }

    const stopParam = params.get('stop_id');
    if (stopParam) {
        window.selectStop(stopParam, params.get('stop_name') || `Arrêt ${stopParam}`);
    }
}

function initIndex() {
    initDashboard();
    setInterval(initDashboard, 600000); 
}


// ==========================================
// --- LOGIQUE SPECIFIQUE : DISPLAY ---
// ==========================================

function updateClock() {
    const now = new Date();
    const clockEl = document.getElementById('live-clock');
    if (clockEl) {
        clockEl.textContent = now.toLocaleTimeString('fr-FR');
    }
}

async function fetchSchedulesDisplay() {
    // Récupération de l'ID passé via dataset HTML
    const stopId = document.body.dataset.stopId;
    if (!stopId) return;

    try {
        const res = await fetch(`/api/stop_schedules/${stopId}`);
        const schedules = await res.json();
        const tbody = document.getElementById('schedules-body');
        
        if (!tbody) return;

        if (schedules.length === 0) {
            tbody.innerHTML = '<tr><td colspan="3" style="text-align: center; color: #777; padding: 50px;">Aucun passage prévu pour le moment.</td></tr>';
            return;
        }

        tbody.innerHTML = '';
        schedules.forEach(s => {
            const delayHtml = renderDelayBadge(s.delay);
            const imminent = isImminent(s.arrival_time);
            const safeDest = s.last_stop_name.replace(/'/g, "\\'");
            tbody.innerHTML += `
                <tr data-route="${s.route_name}" onclick="openTimeline('${s.trip_id}', '${s.route_name}', '${s.route_color}', '${s.route_text_color}', '${safeDest}')" style="cursor: pointer;" title="Suivre le bus en direct">
                    <td><span class="badge${imminent ? ' badge-imminent' : ''}" style="background-color: #${s.route_color}; color: #${s.route_text_color};">${s.route_name}</span></td>
                    <td${imminent ? ' class="dest-imminent"' : ''}>${s.last_stop_name}</td>
                    <td style="text-align: right;" class="time-col"><span class="time-wrap">${delayHtml}<span>${formatTime(s.arrival_time)}</span></span></td>
                </tr>
            `;
        });
        applyRouteFilter();
    } catch (e) { console.error("Erreur de rafraîchissement panneau", e); }
}

let displayAlertsInitialized = false;

async function fetchDisplayAlerts() {
    try {
        const res = await fetch('/api/alerts');
        allAlerts = await res.json();
        allAlerts.forEach((a, idx) => { a._idx = idx; });
        if (!displayAlertsInitialized && currentStopRouteNames.size > 0) {
            selectedAlertFilters = new Set(currentStopRouteNames);
            displayAlertsInitialized = true;
        }
        renderAlertFilterBadges();
        window.filterAlerts();
    } catch (e) {
        const alertsDiv = document.getElementById('alerts-container');
        if (alertsDiv) alertsDiv.innerHTML = "Erreur de chargement des alertes.";
    }
}

async function loadDisplayStopBadges() {
    const stopId = document.body.dataset.stopId;
    const container = document.getElementById('display-stop-badges');
    if (!stopId || !container) return;
    const routes = await fetchStopRoutes(stopId);
    container.innerHTML = renderStopBadges(routes, true);
    applyRouteFilter();

    currentStopRouteNames = new Set(
        routes
            .map(r => r.route_short_name)
            .filter(name => name && name !== 'Global')
    );
    if (!displayAlertsInitialized) {
        selectedAlertFilters = new Set(currentStopRouteNames);
        if (allAlerts.length > 0) {
            displayAlertsInitialized = true;
        }
        renderAlertFilterBadges();
        window.filterAlerts();
    }
}

function initDisplay() {
    const params = new URLSearchParams(window.location.search);
    const linesParam = params.get('lines');
    if (linesParam) {
        selectedRouteFilters = new Set(
            linesParam.split(',').map(s => s.trim()).filter(Boolean)
        );
    }

    setInterval(updateClock, 1000);
    updateClock();

    loadDisplayStopBadges();
    fetchSchedulesDisplay();
    fetchDisplayAlerts();
    setInterval(fetchSchedulesDisplay, 30000);
    setInterval(fetchDisplayAlerts, 600000);
}

// ==========================================
// --- TIMELINE EN DIRECT ---
// ==========================================
let timelineInterval = null;
let timelineSyncInterval = null;
let currentTripId = null;
let busIsCentered = true;

function injectTimelineModal() {
    if (document.getElementById('timeline-modal')) return;
    const div = document.createElement('div');
    div.innerHTML = `
        <div id="timeline-modal" class="modal">
            <div class="modal-content">
                <div style="padding: 15px 20px; border-bottom: 1px solid var(--panel-border); background: var(--panel-bg); border-radius: 16px 16px 0 0; position: relative; z-index: 10; flex-shrink: 0;">
                    <span class="close-modal" onclick="closeTimelineModal()">&times;</span>
                    <h3 id="timeline-title" style="margin: 0; font-size: 1.2em;">Ligne</h3>
                </div>
                <div id="timeline-scroll-area" style="flex: 1; overflow-y: auto; padding: 20px 20px calc(40px + env(safe-area-inset-bottom, 0px)) 20px; position: relative; scroll-behavior: smooth;">
                    <div id="timeline-container" style="position: relative;">
                        <div id="timeline-bus" style="display: none;">
                        </div>
                        <div id="timeline-content"></div>
                    </div>
                </div>
                <button type="button" id="btn-recenter" onclick="centerBus()" title="Recentrer sur le bus" aria-label="Recentrer sur le bus">
                    <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                        <rect x="4" y="3" width="16" height="15" rx="3"></rect>
                        <line x1="4" y1="11" x2="20" y2="11"></line>
                        <line x1="12" y1="3" x2="12" y2="11"></line>
                        <line x1="7" y1="18" x2="7" y2="21"></line>
                        <line x1="17" y1="18" x2="17" y2="21"></line>
                        <circle cx="8" cy="14.5" r="1" fill="currentColor" stroke="none"></circle>
                        <circle cx="16" cy="14.5" r="1" fill="currentColor" stroke="none"></circle>
                    </svg>
                </button>
            </div>
        </div>
    `;
    document.body.appendChild(div.firstElementChild);
}

window.openTimeline = async function(tripId, route, color, text, dest) {
    currentTripId = tripId;
    document.getElementById('timeline-modal').style.display = 'block';
    document.getElementById('timeline-title').innerHTML = `<span class="badge" style="background-color: #${color}; color: #${text};">${route}</span> ${dest}`;
    document.getElementById('timeline-content').innerHTML = '<p style="text-align:center; margin-top: 50px;">Localisation du bus...</p>';
    document.getElementById('timeline-bus').style.display = 'none';

    await renderTimelineData();

    clearInterval(timelineInterval);
    clearInterval(timelineSyncInterval);
    timelineInterval = setInterval(updateBusPosition, 1000);
    timelineSyncInterval = setInterval(renderTimelineData, 30000); 

    busIsCentered = true;
    document.getElementById('btn-recenter').style.display = 'none';
    
    const scrollArea = document.getElementById('timeline-scroll-area');
    scrollArea.style.scrollBehavior = 'auto'; // Coupe le smooth-scroll natif pendant l'écoute manuel
    scrollArea.onscroll = () => {
        if (busIsCentered) {
            busIsCentered = false;
            document.getElementById('btn-recenter').style.display = 'inline-flex';
        }
    };
};

window.closeTimelineModal = function() {
    document.getElementById('timeline-modal').style.display = 'none';
    clearInterval(timelineInterval);
    clearInterval(timelineSyncInterval);
    currentTripId = null;
};

async function renderTimelineData() {
    if (!currentTripId) return;
    try {
        const res = await fetch(`/api/trip/${currentTripId}`);
        const stops = await res.json();
        if (stops.length === 0) return;

        const container = document.getElementById('timeline-content');
        const scrollArea = document.getElementById('timeline-scroll-area');
        
        // 1. ANCRAGE VISUEL (Anti-Saut de scroll au rafraîchissement)
        let anchorIndex = -1;
        let anchorOffset = 0;
        if (container.children.length > 0 && document.querySelectorAll('.tl-stop').length === stops.length) {
            const scrollTop = scrollArea.scrollTop;
            let minDist = Infinity;
            Array.from(document.querySelectorAll('.tl-stop')).forEach((el, idx) => {
                const dist = Math.abs(el.offsetTop - scrollTop);
                if (dist < minDist) {
                    minDist = dist;
                    anchorIndex = idx;
                    anchorOffset = el.offsetTop - scrollTop;
                }
            });
        }

        // 2. DOM Binding
        const isRebuild = document.querySelectorAll('.tl-stop').length !== stops.length;
        if (isRebuild) {
            let html = '';
            for (let i = 0; i < stops.length; i++) {
                const s = stops[i];
                html += `
                    <div class="tl-stop" id="tl-stop-${i}" data-time="${s.arrival_time}">
                        <div class="tl-dot"></div>
                        <div class="tl-info">
                            <div class="tl-name">${s.stop_name}</div>
                            <div class="tl-time" id="tl-time-${i}">${formatTime(s.arrival_time)}</div>
                        </div>
                    </div>
                `;
                if (i < stops.length - 1) {
                    html += `<div class="tl-segment" id="tl-seg-${i}"><div class="tl-duration" id="tl-dur-${i}"></div></div>`;
                }
            }
            container.innerHTML = html;
        } else {
            stops.forEach((s, i) => {
                document.getElementById(`tl-stop-${i}`).dataset.time = s.arrival_time;
                document.getElementById(`tl-time-${i}`).innerText = formatTime(s.arrival_time);
            });
        }

        // 3. Calcul Proportionnel & Classes "Passées"
        const now = Date.now() / 1000;
        for (let i = 0; i < stops.length; i++) {
            const stopEl = document.getElementById(`tl-stop-${i}`);
            if (stops[i].arrival_time < now - 15) stopEl.classList.add('tl-passed');
            else stopEl.classList.remove('tl-passed');

            if (i < stops.length - 1) {
                const dt = stops[i+1].arrival_time - stops[i].arrival_time;
                const segEl = document.getElementById(`tl-seg-${i}`);
                const durEl = document.getElementById(`tl-dur-${i}`);
                
                // Formule de déformation : Min 50px, Max 180px
                const height = Math.max(50, Math.min(180, (dt / 60) * 30));
                segEl.style.height = `${height}px`;
                
                // Affichage du "X min" seulement s'il y a de la place
                if (height > 65 && dt >= 60) {
                    durEl.innerText = `${Math.round(dt / 60)} min`;
                    durEl.style.display = 'block';
                } else {
                    durEl.style.display = 'none';
                }
                
                if (stops[i+1].arrival_time < now - 15) segEl.classList.add('tl-passed');
                else segEl.classList.remove('tl-passed');
            }
        }
        
        // 4. Restauration invisible de la caméra
        if (!isRebuild && anchorIndex !== -1) {
            const anchorEl = document.getElementById(`tl-stop-${anchorIndex}`);
            if (anchorEl) scrollArea.scrollTop = anchorEl.offsetTop - anchorOffset;
        }
        updateBusPosition();

    } catch (e) { console.error("Erreur Timeline", e); }
}

function updateBusPosition() {
    if (!currentTripId) return;
    const stops = Array.from(document.querySelectorAll('.tl-stop'));
    if (stops.length === 0) return;

    const now = Date.now() / 1000;
    let busY = 0;
    let found = false;
    const busEl = document.getElementById('timeline-bus');

    for (let i = 0; i < stops.length - 1; i++) {
        const t1 = parseFloat(stops[i].dataset.time);
        const t2 = parseFloat(stops[i+1].dataset.time);
        
        if (now >= t1 && now < t2) {
            const progress = (now - t1) / (t2 - t1);
            // On calcule l'interpolation exacte entre les centres des deux points d'arrêt
            const y1 = stops[i].offsetTop;
            const y2 = stops[i+1].offsetTop;
            busY = y1 + 9 + (progress * (y2 - y1)); // Le +9 correspond au centre du rond SVG
            found = true;
            break;
        }
    }

    if (!found && now < parseFloat(stops[0].dataset.time)) {
        busY = stops[0].offsetTop + 9;
        found = true;
    }

    if (!found && now >= parseFloat(stops[stops.length-1].dataset.time)) {
        busY = stops[stops.length-1].offsetTop + 9;
        found = true;
    }

    if (found) {
        busEl.style.display = 'flex';
        busEl.style.top = `${busY - 15}px`; // Ajustement vertical de l'icône Bus (30px / 2)

        if (busIsCentered) {
            const scrollArea = document.getElementById('timeline-scroll-area');
            const targetScroll = busY - (scrollArea.offsetHeight / 2);
            scrollArea.onscroll = null; // Stoppe l'écoute temporairement pour ne pas déclencher le bouton
            scrollArea.style.scrollBehavior = 'smooth';
            scrollArea.scrollTop = Math.max(0, targetScroll);
            
            setTimeout(() => {
                scrollArea.style.scrollBehavior = 'auto';
                scrollArea.onscroll = () => {
                    if (busIsCentered) {
                        busIsCentered = false;
                        document.getElementById('btn-recenter').style.display = 'inline-flex';
                    }
                };
            }, 400); 
        }
    }
}

window.centerBus = function() {
    busIsCentered = true;
    document.getElementById('btn-recenter').style.display = 'none';
    updateBusPosition();
};