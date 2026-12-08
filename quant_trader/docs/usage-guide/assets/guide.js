(function () {
  var links = Array.prototype.slice.call(
    document.querySelectorAll('.toc a[href^="#"]')
  );
  var targetMap = {};
  links.forEach(function (link) {
    var id = link.getAttribute('href').slice(1);
    var el = document.getElementById(id);
    if (el) targetMap[id] = { link: link, el: el };
  });
  var ids = Object.keys(targetMap);

  function setActive(id) {
    links.forEach(function (link) {
      link.classList.toggle(
        'active',
        link.getAttribute('href') === '#' + id
      );
    });
  }

  function onScroll() {
    var y = window.scrollY + 130;
    var current = ids.length ? ids[0] : null;
    ids.forEach(function (id) {
      if (targetMap[id].el.offsetTop <= y) current = id;
    });
    if (current) setActive(current);
  }

  window.addEventListener('scroll', onScroll, { passive: true });
  window.addEventListener('hashchange', function () {
    var id = window.location.hash.slice(1);
    if (id) setActive(id);
  });
  onScroll();
})();
