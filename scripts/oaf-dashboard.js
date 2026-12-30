    // One request per URL. Never let a stale response overwrite a new sample.
    var dashboardPending = Object.create(null);
    function dashboardGet(url, callback) {
        if (document.hidden || dashboardPending[url]) return;
        var xhr = new XMLHttpRequest();
        xhr.open('GET', url, true);
        xhr.timeout = 10000;
        xhr.setRequestHeader('Cache-Control', 'no-cache');
        xhr.onloadend = function() {
            if (dashboardPending[url] !== xhr) return;
            delete dashboardPending[url];
            if (!document.hidden && xhr.status >= 200 && xhr.status < 300)
                callback(xhr, xhr.responseText);
        };
        dashboardPending[url] = xhr;
        try { xhr.send(); }
        catch (err) { delete dashboardPending[url]; throw err; }
    }

    function pollLiveDashboard() {
        fetchDashboardCommon();
        fetchActiveUsers();
    }

    function pollDashboardReports(initial) {
        fetchDashboardData();
        fetchAllAppTypeStats();
        if (wanFlow) return;
        // Without a WAN sample renderWanTraffic() cannot retry a failed
        // history request. Successful 30-day responses clear historyRetryAt.
        if (currentTrafficStatsType === 'days30') {
            if ((initial || !trafficHistory || historyRetryAt) && Date.now() >= historyRetryAt)
                fetchHistoryTrafficData('days30');
        }
        else if (!initial && currentTrafficStatsType === 'today')
            fetchHistoryTrafficData('today');
    }

    var liveTimer = null, reportTimer = null;
    function syncDashboardPolling() {
        if (document.hidden) {
            clearInterval(liveTimer);
            clearInterval(reportTimer);
            liveTimer = reportTimer = null;
            Object.keys(dashboardPending).forEach(function(url) {
                var xhr = dashboardPending[url];
                delete dashboardPending[url];
                if (url.indexOf('/get_history_traffic_stats') >= 0) historyRetryAt = 0;
                xhr.abort();
            });
            return;
        }
        if (liveTimer !== null) return;
        pollLiveDashboard();
        pollDashboardReports(true);
        liveTimer = setInterval(pollLiveDashboard, 2000);
        reportTimer = setInterval(pollDashboardReports, 3000);
    }

    // Pick six legible ticks from the required step, not the chart peak.
    function wanRateInterval(peak) {
        var step = Math.max(1, (Number(peak) || 0) / 6);
        var unit = 1;
        while (step >= 1024 && unit < 1073741824) {
            step /= 1024;
            unit *= 1024;
        }
        var ticks = [1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 30,
                     40, 50, 60, 80, 100, 120, 150, 200, 250, 300, 400, 500, 600, 800, 1024];
        for (var i = 0; i < ticks.length; i++)
            if (step <= ticks[i]) return Math.ceil(ticks[i] * unit);
        return Math.ceil(step * unit);
    }
