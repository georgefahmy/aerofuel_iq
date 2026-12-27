(function () {
    'use strict';

    var PROBE_ID = 'duo-safe-area-probe';
    var ROOT_CLASSES = ['duo-side-rail', 'duo-side-rail-right', 'duo-side-rail-left'];
    var ROOT_VARS = ['--duo-rail-inset', '--duo-rail-width', '--duo-rail-edge-offset'];
    var orientationTimer = null;

    function ensureProbe() {
        if (!document.body) {
            return null;
        }
        var probe = document.getElementById(PROBE_ID);
        if (!probe) {
            probe = document.createElement('div');
            probe.id = PROBE_ID;
            probe.setAttribute('aria-hidden', 'true');
            probe.style.cssText = [
                'position:fixed',
                'top:0',
                'left:0',
                'width:1px',
                'height:1px',
                'padding-top:env(safe-area-inset-top, 0px)',
                'padding-right:env(safe-area-inset-right, 0px)',
                'padding-bottom:env(safe-area-inset-bottom, 0px)',
                'padding-left:env(safe-area-inset-left, 0px)',
                'opacity:0',
                'visibility:hidden',
                'pointer-events:none',
                'z-index:-1',
                'box-sizing:border-box'
            ].join(';');
            document.body.appendChild(probe);
        }
        return probe;
    }

    function getPreviewSide() {
        try {
            var params = new URLSearchParams(window.location.search || '');
            var preview = (params.get('duo_preview') || '').toLowerCase();
            if (preview === 'right' || preview === 'left') {
                return preview;
            }
        } catch (err) {
            // Ignore malformed URL search strings
        }
        return null;
    }

    function closeAllSheets() {
        var sheets = document.querySelectorAll('.duo-bottom-sheet.active');
        for (var i = 0; i < sheets.length; i++) {
            sheets[i].classList.remove('active');
        }
        var backdrop = document.getElementById('duo-sheet-backdrop');
        if (backdrop) {
            backdrop.classList.remove('active');
        }
    }

    function toggleSheet(sheetId) {
        var sheet = document.getElementById(sheetId);
        var backdrop = document.getElementById('duo-sheet-backdrop');
        if (!sheet || !backdrop) return;
        var isActive = sheet.classList.contains('active');
        closeAllSheets();
        if (!isActive) {
            sheet.classList.add('active');
            backdrop.classList.add('active');
        }
    }

    function clearDuoSideRail() {
        closeAllSheets();
        var root = document.documentElement;
        if (!root) return;
        for (var i = 0; i < ROOT_CLASSES.length; i++) {
            root.classList.remove(ROOT_CLASSES[i]);
        }
        for (var j = 0; j < ROOT_VARS.length; j++) {
            root.style.removeProperty(ROOT_VARS[j]);
        }
    }

    function applyDuoSideRail(side, sideInset) {
        var root = document.documentElement;
        if (!root) return;
        var railWidth = Math.max(48, Math.min(60, Math.round(sideInset - 12)));
        var edgeOffset = Math.max(4, Math.round((sideInset - railWidth) / 2));

        root.classList.add('duo-side-rail');
        root.classList.toggle('duo-side-rail-right', side === 'right');
        root.classList.toggle('duo-side-rail-left', side === 'left');

        root.style.setProperty('--duo-rail-inset', Math.round(sideInset) + 'px');
        root.style.setProperty('--duo-rail-width', railWidth + 'px');
        root.style.setProperty('--duo-rail-edge-offset', edgeOffset + 'px');
    }

    function updateDuoSideRail() {
        var width = window.innerWidth || document.documentElement.clientWidth || 0;
        var height = window.innerHeight || document.documentElement.clientHeight || 0;

        if (width > 860 || height < 440) {
            clearDuoSideRail();
            return;
        }

        var previewSide = getPreviewSide();
        if (previewSide) {
            applyDuoSideRail(previewSide, 76);
            return;
        }

        var probe = ensureProbe();
        if (!probe) {
            return;
        }

        var computed = window.getComputedStyle(probe);
        var rightInset = parseFloat(computed.paddingRight) || 0;
        var leftInset = parseFloat(computed.paddingLeft) || 0;

        var side = rightInset >= leftInset ? 'right' : 'left';
        var dominant = Math.max(rightInset, leftInset);
        var opposite = Math.min(rightInset, leftInset);

        if (dominant >= 44 && (opposite < 32 || (dominant - opposite) >= 24)) {
            applyDuoSideRail(side, dominant);
        } else {
            clearDuoSideRail();
        }
    }

    window.updateDuoSideRail = updateDuoSideRail;
    window.DuoSheet = {
        toggle: toggleSheet,
        closeAll: closeAllSheets
    };

    document.addEventListener('keydown', function (e) {
        if (e && e.key === 'Escape') {
            closeAllSheets();
            if (typeof window.closeAllMobileDrawers === 'function') {
                window.closeAllMobileDrawers();
            }
        }
    });

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () {
            updateDuoSideRail();
            window.requestAnimationFrame(updateDuoSideRail);
        });
    } else {
        updateDuoSideRail();
        window.requestAnimationFrame(updateDuoSideRail);
    }

    window.addEventListener('load', updateDuoSideRail);
    window.addEventListener('pageshow', updateDuoSideRail);
    window.addEventListener('resize', updateDuoSideRail);
    window.addEventListener('orientationchange', function () {
        updateDuoSideRail();
        if (orientationTimer) {
            window.clearTimeout(orientationTimer);
        }
        orientationTimer = window.setTimeout(updateDuoSideRail, 150);
    });

    if (window.visualViewport && typeof window.visualViewport.addEventListener === 'function') {
        window.visualViewport.addEventListener('resize', updateDuoSideRail);
    }
})();
