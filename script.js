(function () {
  var nb = document.getElementById('navbtn'), side = document.getElementById('side');
  if (nb && side) nb.addEventListener('click', function () { side.classList.toggle('open'); });
  var pb = document.getElementById('printbtn');
  if (pb) pb.addEventListener('click', function () { window.print(); });
  document.querySelectorAll('form[data-confirm]').forEach(function (f) {
    f.addEventListener('submit', function (e) { if (!confirm(f.dataset.confirm)) e.preventDefault(); });
  });
  var tf = document.getElementById('txform');
  if (tf) {
    var sync = function () {
      var k = tf.querySelector('input[name=type]:checked').value;
      tf.querySelectorAll('[data-for]').forEach(function (l) { l.style.display = l.dataset.for === k ? '' : 'none'; });
      var cs = document.getElementById('cust'), o = cs.options[cs.selectedIndex];
      document.getElementById('balnote').textContent = o && o.dataset.bal ? 'Current balance: ' + o.dataset.bal : '';
    };
    tf.addEventListener('change', sync); sync();
  }
  function draw() {
    var box = document.getElementById('charts');
    if (!box || typeof Chart === 'undefined') return;
    var d = JSON.parse(box.dataset.charts), C = ['#2563eb', '#15803d', '#b45309', '#b91c1c', '#0f766e'];
    var opt = { responsive: true, maintainAspectRatio: false };
    new Chart(document.getElementById('c1'), { type: 'bar', data: { labels: ['Credit given', 'Payments received'], datasets: [{ data: d.cvp, backgroundColor: [C[3], C[1]] }] }, options: Object.assign({ plugins: { legend: { display: false } } }, opt) });
    new Chart(document.getElementById('c2'), { type: 'line', data: { labels: d.months, datasets: [{ label: 'Credit', data: d.mg, borderColor: C[3] }, { label: 'Payments', data: d.mr, borderColor: C[1] }] }, options: opt });
    new Chart(document.getElementById('c3'), { type: 'bar', data: { labels: d.top, datasets: [{ data: d.topv, backgroundColor: C[0] }] }, options: Object.assign({ indexAxis: 'y', plugins: { legend: { display: false } } }, opt) });
    new Chart(document.getElementById('c4'), { type: 'doughnut', data: { labels: d.stat_labels, datasets: [{ data: d.stat, backgroundColor: [C[1], C[0], C[2], C[3], C[4]] }] }, options: opt });
  }
  if (document.readyState === 'complete') draw(); else window.addEventListener('load', draw);
})();
