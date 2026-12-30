// Tombol mata untuk melihat/menyembunyikan password
(function () {
  var eye = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
  var eyeOff = eye.replace('</svg>', '<path d="M4 4l16 16"/></svg>');
  document.querySelectorAll('input[type="password"]').forEach(function (input) {
    var wrap = document.createElement('span');
    wrap.style.cssText = 'display:flex;align-items:center;gap:8px;flex:1;width:100%';
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    input.style.flex = '1';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.style.cssText = 'background:none;border:0;cursor:pointer;color:#777;padding:0';
    function render() {
      var hidden = input.type === 'password';
      btn.innerHTML = hidden ? eye : eyeOff;
      btn.setAttribute('aria-label', hidden ? 'Lihat password' : 'Sembunyikan password');
    }
    btn.addEventListener('click', function () {
      input.type = input.type === 'password' ? 'text' : 'password';
      render();
    });
    render();
    wrap.appendChild(btn);
  });
})();
