(function () {
  'use strict';
  if (window.innerWidth <= 860) {
    var nc = document.getElementById('nav-controls');
    var mw = document.getElementById('map-wrapper');
    if (nc && mw) {
      nc.classList.add('mobile-drawer');
      mw.appendChild(nc);
    }
  }
})();
