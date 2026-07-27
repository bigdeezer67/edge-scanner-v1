console.log("Dashboard JS Loaded!");

const REFRESH_MS = 10000;

async function refreshDashboard() {
    try {
        const res = await fetch("/api/dashboard");
        const data = await res.json();

        updateMetrics(data.metrics);
        updateCommandCenter(data.command_center);
        updateLiveSignals(data.signals);
        notifyHighConvictionSignals(data.signals);
        updateRecentActivity(data.activity);
        updateLiveStatus();

    } catch (e) {
        console.error("Dashboard refresh failed:", e);
    }
}

function findPanelByTitle(title) {
    const panels = document.querySelectorAll(".panel");

    for (const panel of panels) {
        const header = panel.querySelector(".panel-header h2");

        if (header && header.innerText.trim() === title) {
            return panel;
        }
    }

    return null;
}

function updateMetrics(metrics) {
    if (!metrics) return;

    const cards = document.querySelectorAll(".metric-card");

    cards.forEach(card => {
        const text = card.innerText.toLowerCase();
        const value = card.querySelector(".metric-value, h2");

        if (!value) return;

        if (text.includes("markets")) value.innerText = metrics.markets;
        if (text.includes("trades")) value.innerText = metrics.trades;
        if (text.includes("wallets")) value.innerText = metrics.wallets;
        if (text.includes("signals")) value.innerText = metrics.signals;
    });
}

function updateLiveSignals(signals) {
    if (!signals) return;

    const panel = findPanelByTitle("Live Signals");
    if (!panel) return;

    const header = panel.querySelector(".panel-header");

    panel.innerHTML = "";
    panel.appendChild(header);

    const count = header.querySelector("span");
    if (count) {
        count.innerText = `${signals.length} Active`;
    }

    signals.slice(0, 10).forEach(signal => {
        const confidence = signal.confidence ?? signal.conviction_score ?? 0;
        const status = signal.status ?? signal.conviction_level ?? "BUILDING";
        const decision = signal.decision || {
    decision_score: 0,
    grade: "D",
    action: "IGNORE"
};
        const card = document.createElement("div");
        card.className = "signal-card hover-card";

        card.innerHTML = `
            <div style="display:flex;justify-content:space-between;align-items:center;">
                <div>
                    <div class="signal-title">${signal.market_slug || "Unknown Market"}</div>
                    <div class="signal-outcome">${signal.outcome || ""}</div>
                </div>

                <div style="
                    background:#00d08422;
                    color:#00d084;
                    padding:6px 14px;
                    border-radius:999px;
                    font-size:13px;
                    font-weight:600;
                ">
                    ${decision.grade} · ${decision.action}
                </div>
            </div>

            <div style="margin:18px 0 8px;">
                <div style="
                    display:flex;
                    justify-content:space-between;
                    margin-bottom:8px;
                    font-size:13px;
                    color:#95a5bd;
                ">
                    <span>Confidence</span>
                    <span>${confidence}%</span>
                </div>

                <div style="
                    height:10px;
                    background:#1b2331;
                    border-radius:999px;
                    overflow:hidden;
                ">
                    <div style="
                        height:100%;
                        width:${confidence}%;
                        background:linear-gradient(90deg,#00d084,#4da3ff);
                        transition:width .4s ease;
                    "></div>
                </div>
            </div>

            <div style="
                display:grid;
                grid-template-columns:repeat(4,1fr);
                gap:16px;
                margin-top:18px;
            ">
                <div>
                    <small>Wallets</small>
                    <h3>${signal.wallet_count ?? 0}</h3>
                </div>

                <div>
                    <small>Pressure</small>
                    <h3>${signal.pressure_score ?? 0}</h3>
                </div>

                <div>
                    <small>Decision Score</small>
                    <h3>${decision.decision_score}</h3>
                </div>

                <div>
                    <small>Opposition</small>
                    <h3>${signal.opposition_penalty ?? 0}</h3>
                </div>
            </div>

            <div style="
                display:flex;
                justify-content:space-between;
                align-items:center;
                margin-top:18px;
                color:#95a5bd;
                font-size:13px;
            ">
                <div>Updated just now</div>

                <a
                    href="/signals/${signal.signal_uuid}"
                    style="color:#4da3ff;text-decoration:none;font-weight:600;"
                >
                    View →
                </a>
            </div>
        `;

        panel.appendChild(card);
    });
}

function updateCommandCenter(commandCenter) {
    if (!commandCenter) return;

    const headline = document.getElementById("commandCenterHeadline");
    const bias = document.getElementById("commandCenterBias");
    const summary = document.getElementById("commandCenterSummary");

    if (headline) {
        headline.innerText = commandCenter.headline || "Smart Money Summary";
    }

    if (bias) {
        bias.innerText = commandCenter.market_bias || "NEUTRAL";
    }

    if (summary) {
        summary.innerHTML = "";

        (commandCenter.summary || []).forEach(item => {
            const row = document.createElement("div");
            row.className = "wallet-row";

            row.innerHTML = `<div>${item}</div>`;

            summary.appendChild(row);
        });
    }
}

function updateRecentActivity(activity) {
    if (!activity) return;

    const panel = findPanelByTitle("Recent Activity");
    if (!panel) return;

    const header = panel.querySelector(".panel-header");

    panel.innerHTML = "";
    panel.appendChild(header);

    activity.slice(0, 8).forEach(event => {
        const row = document.createElement("div");
        row.className = "wallet-row";

        row.innerHTML = `
            <div>
                <strong>${event.event_type || "EVENT"}</strong><br>
                <small>${event.market_slug || ""}</small>
            </div>

            <div style="text-align:right;">
                <strong>${event.new_status || ""}</strong><br>
                <small>${event.new_confidence || 0}%</small>
            </div>
        `;

        panel.appendChild(row);
    });
}

function updateLiveStatus() {
    const statusBoxes = document.querySelectorAll(".status small");

    statusBoxes.forEach(status => {
        status.innerText = "Updated just now";
    });
}

setInterval(refreshDashboard, REFRESH_MS);
refreshDashboard();

let lastSmartMoneyKeys = new Set();

async function refreshSmartMoneyFeed() {
    try {
        const res = await fetch("/api/smart-money/activity");
        const data = await res.json();

        const feed = document.getElementById("smartMoneyFeed");
        if (!feed || !data.activity) return;

        const newKeys = new Set();

        feed.innerHTML = "";

        data.activity.slice(0, 10).forEach(item => {
            const key = `${item.wallet_address}-${item.condition_id}-${item.timestamp}-${item.price}-${item.size}`;
            newKeys.add(key);

            const row = document.createElement("div");
            row.className = "wallet-row";

            if (!lastSmartMoneyKeys.has(key)) {
                row.classList.add("feed-row-new");
            }

            const score = item.score ?? 0;

            let label = "TRACKED";
            if (score >= 90) label = "🏆 ELITE";
            else if (score >= 75) label = "🔥 HOT";
            else if (score >= 50) label = "✅ SMART";

            row.innerHTML = `
                <div>
                    <span class="feed-badge">${label}</span><br>

                    <a href="/wallets/${item.wallet_address}" style="color:#4da3ff;text-decoration:none;font-weight:600;">
                        ${item.wallet_address.slice(0, 10)}...
                    </a>

                    <div class="feed-market">
                        ${item.side || ""} ${item.outcome || ""} · ${item.market_slug || ""}
                    </div>
                </div>

                <div style="text-align:right;">
                    <strong class="feed-price">${item.price ?? 0}</strong><br>
                    <small class="feed-size">Size ${item.size ?? 0}</small>
                </div>
            `;

            feed.appendChild(row);
        });

        lastSmartMoneyKeys = newKeys;

    } catch (err) {
        console.error("Smart money feed failed:", err);
    }
}

setInterval(refreshSmartMoneyFeed, 10000);
refreshSmartMoneyFeed();

let notifiedSignalIds = new Set();

function requestNotificationPermission() {
    if (!("Notification" in window)) return;

    if (Notification.permission === "default") {
        Notification.requestPermission();
    }
}

function notifyHighConvictionSignals(signals) {
    if (!("Notification" in window)) return;
    if (Notification.permission !== "granted") return;
    if (!signals) return;

    signals.forEach(signal => {
        const confidence = signal.confidence ?? signal.conviction_score ?? 0;
        const signalId = signal.signal_uuid;

        if (confidence >= 75 && signalId && !notifiedSignalIds.has(signalId)) {
            notifiedSignalIds.add(signalId);

            new Notification("🔥 High-Conviction Nexora Signal", {
                body: `${signal.market_slug} · ${signal.outcome} · ${confidence}% confidence`,
            });
        }
    });
}
requestNotificationPermission();

const testButton = document.getElementById("testNotification");

if (testButton) {
    testButton.addEventListener("click", () => {

        if (Notification.permission !== "granted") {
            alert("Notifications are not enabled.");
            return;
        }

        new Notification("🚀 Nexora Test Alert", {
            body: "High-conviction smart money signal detected.",
        });

    });
}
