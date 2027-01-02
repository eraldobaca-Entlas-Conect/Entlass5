/* Order form: suggestions and shortcuts, so that a ward needs few taps. */
(function(){
  'use strict';

  function $(id){ return document.getElementById(id); }
  function pad(n){ return (n < 10 ? '0' : '') + n; }

  var form = document.querySelector('main.quick form');
  var name = $('patient_name'), list = $('patient_list'), hint = $('patient_hint');

  // Places a health insurer does not pay for. Only a tip: the ward decides.
  var PRIVATE_PLACES = /flughafen|airport|bahnhof|einkauf|supermarkt|shopping|\brewe\b|\bedeka\b|\baldi\b|\blidl\b|\bdm\b|rossmann|friseur|restaurant|caf[eé]|kino|theater|hotel|friedhof|kirche|moschee/i;

  // ---- what to show: help question, insurer or invoice details
  function sync(){
    $('help_field').hidden = form.elements.transport_type.value !== 'sitzend';
    var pay = form.elements.pay_type.value;
    document.querySelectorAll('[data-pay]').forEach(function(x){ x.hidden = x.dataset.pay !== pay; });
    $('private_tip').hidden = pay === 'privat' ||
      !PRIVATE_PLACES.test($('pickup').value + ' ' + $('destination').value);
  }
  form.addEventListener('change', sync);
  $('destination').addEventListener('input', sync);
  $('pickup').addEventListener('input', sync);
  $('private_tip').querySelector('button').addEventListener('click', function(){
    form.elements.pay_type.value = 'privat';
    sync();
  });
  sync();

  // ---- dispatcher picks a facility: its address becomes the pickup
  var org = $('org_id'), fromOrg = '';
  if(org){
    org.addEventListener('change', function(){
      var next = org.selectedOptions[0].dataset.pickup || '';
      if(!$('pickup').value || $('pickup').value === fromOrg){ $('pickup').value = next; }
      fromOrg = next;
    });
  }

  // ---- swap pickup and destination
  $('swap').addEventListener('click', function(){
    var p = $('pickup').value;
    $('pickup').value = $('destination').value;
    $('destination').value = p;
    sync();
  });

  // ---- time shortcuts
  document.querySelectorAll('.chips button').forEach(function(b){
    b.addEventListener('click', function(){
      if(b.dataset.at){
        $('date').value = b.dataset.day;
        $('pickup_time').value = b.dataset.at;
      }else{
        var d = new Date(Date.now() + b.dataset.in * 60000);
        d.setMinutes(Math.ceil(d.getMinutes() / 5) * 5);
        $('date').value = d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
        $('pickup_time').value = pad(d.getHours()) + ':' + pad(d.getMinutes());
      }
      document.querySelectorAll('.chips button').forEach(function(x){ x.classList.toggle('on', x === b); });
    });
  });

  // ---- known patients
  var timer = null, asked = 0;

  function close(){ list.hidden = true; list.textContent = ''; }

  function use(p){
    name.value = p.patient_name;
    ['patient_ref', 'insurance_no', 'payer', 'treatment_facility', 'family_email', 'invoice_email', 'billing_address'].forEach(function(k){
      $(k).value = p[k] || '';
    });
    form.elements.transport_type.value = p.transport_type;
    form.elements.needs_help.value = p.needs_help === 0 ? '0' : '1';
    // The route is taken over only where nothing was entered yet.
    if(!$('destination').value && p.destination !== $('pickup').value){
      $('destination').value = p.destination || '';
      if(p.distance_km != null){ $('distance_km').value = p.distance_km; }
    }
    hint.textContent = 'Daten vom letzten Auftrag übernommen. Bitte kurz prüfen.';
    sync();
    close();
  }

  name.addEventListener('input', function(){
    hint.textContent = '';
    clearTimeout(timer);
    var q = name.value.trim(), no = ++asked;
    if(q.length < 2){ close(); return; }
    timer = setTimeout(function(){
      fetch('/api/patients?q=' + encodeURIComponent(q), {credentials: 'same-origin'})
        .then(function(r){ return r.ok && !r.redirected ? r.json() : []; })
        .then(function(found){
          if(no !== asked){ return; }
          close();
          found.forEach(function(p){
            var b = document.createElement('button'), s = document.createElement('small');
            b.type = 'button';
            b.textContent = p.patient_name;
            s.textContent = [p.payer, p.destination].filter(Boolean).join(' · ');
            b.appendChild(s);
            b.addEventListener('click', function(){ use(p); });
            list.appendChild(b);
          });
          list.hidden = !found.length;
        })
        .catch(close);
    }, 200);
  });

  document.addEventListener('click', function(e){ if(!e.target.closest('.suggest')){ close(); } });
  document.addEventListener('keydown', function(e){ if(e.key === 'Escape'){ close(); } });

  // ---- a required or invalid field inside "Weitere Angaben" must be visible
  form.addEventListener('invalid', function(e){
    var box = e.target.closest('details');
    if(box){ box.open = true; }
  }, true);
})();
