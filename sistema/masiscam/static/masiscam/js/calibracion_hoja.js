(() => {
  const form = document.querySelector('#calibracion-formato');
  if (!form) return;
  // Aritmética decimal exacta con BigInt (sin coma flotante): se escala todo al mayor número de decimales presente.
  const parse = text => {
    const t = String(text ?? '').trim().replace(',', '.');
    const m = /^(-?)(\d+)(?:\.(\d+))?$/.exec(t);
    return m ? {neg: m[1] === '-', digits: m[2] + (m[3] || ''), scale: (m[3] || '').length} : null;
  };
  const toBig = (p, scale) => {
    const v = BigInt(p.digits + '0'.repeat(scale - p.scale));
    return p.neg ? -v : v;
  };
  const fmt = (v, scale) => {
    const neg = v < 0n; let s = (neg ? -v : v).toString().padStart(scale + 1, '0');
    if (scale) s = s.slice(0, -scale) + '.' + s.slice(-scale);
    if (s.includes('.')) s = s.replace(/0+$/, '').replace(/\.$/, '');
    return (neg ? '-' : '') + s;
  };
  const valores = nodos => nodos.map(i => parse(i.value)).filter(Boolean);
  const unir = lista => {
    const scale = Math.max(0, ...lista.map(p => p.scale));
    return {scale, nums: lista.map(p => toBig(p, scale))};
  };
  const salida = (sel, texto) => form.querySelectorAll(sel).forEach(o => { o.textContent = texto; });
  function recalcular() {
    const shims = valores([...form.querySelectorAll('[data-shim-espesor]')]);
    if (shims.length) { const {scale, nums} = unir(shims); salida('[data-total-shims]', fmt(nums.reduce((a, b) => a + b, 0n), scale)); }
    else salida('[data-total-shims]', 'Pendiente');
    const b = parse(form.querySelector('[data-calc=backlash]')?.value), t = parse(form.querySelector('[data-calc=tolerancia]')?.value);
    if (b && t) { const {scale, nums} = unir([b, t]); salida('[data-total-calibracion]', fmt(nums[0] + nums[1], scale)); }
    else salida('[data-total-calibracion]', 'Pendiente');
    const med = valores([...form.querySelectorAll('[data-calc=medicion]')]);
    if (med.length) {
      const {scale, nums} = unir(med);
      salida('[data-minimo]', fmt(nums.reduce((a, b) => a < b ? a : b), scale));
      salida('[data-maximo]', fmt(nums.reduce((a, b) => a > b ? a : b), scale));
    } else { salida('[data-minimo]', 'Pendiente'); salida('[data-maximo]', 'Pendiente'); }
  }
  const contenedor = form.querySelector('[data-shims]');
  form.querySelector('[data-shim-agregar]')?.addEventListener('click', () => {
    const base = contenedor.querySelector('[data-shim-fila]');
    const nueva = base.cloneNode(true);
    nueva.querySelectorAll('input').forEach(i => { i.value = ''; });
    contenedor.append(nueva);
    nueva.querySelector('input')?.focus();
    recalcular();
  });
  contenedor?.addEventListener('click', e => {
    const quitar = e.target.closest('[data-shim-quitar]');
    if (!quitar) return;
    const filas = contenedor.querySelectorAll('[data-shim-fila]');
    if (filas.length > 1) quitar.closest('[data-shim-fila]').remove();
    else filas[0].querySelectorAll('input').forEach(i => { i.value = ''; });   // la última fila se vacía, no se elimina
    recalcular();
  });
  form.addEventListener('input', recalcular);
  recalcular();
})();
