/* MobiVita opening animation and sound.
   Shown once per visit. Browsers allow sound only after the user has tapped
   something; if the opening had to stay silent, the sound comes right after
   a successful login instead. */
(function(){
  'use strict';

  var root = document.documentElement;
  var LENGTH = 2100;            // ms until the page is revealed
  var ctx = null;

  function store(kind, key, value){
    try{
      var s = window[kind];
      if(value === undefined){ return s.getItem(key); }
      s.setItem(key, value);
    }catch(e){ return null; }
  }

  function soundOn(){ return store('localStorage', 'mv-sound') !== 'off'; }
  function calm(){ return window.matchMedia('(prefers-reduced-motion: reduce)').matches; }

  function audio(){
    var A = window.AudioContext || window.webkitAudioContext;
    if(!ctx && A){ try{ ctx = new A(); }catch(e){} }
    return ctx;
  }

  /* Own sound, no recording: a soft breath while the road is drawn, then a
     low note and two rising bell tones when the logo arrives. */
  function compose(c, t){
    var out = c.createGain();
    out.gain.value = .85;
    out.connect(c.destination);

    var n = Math.floor(c.sampleRate * .9);
    var b = c.createBuffer(1, n, c.sampleRate);
    var d = b.getChannelData(0);
    for(var i = 0; i < n; i++){ d[i] = Math.random() * 2 - 1; }
    var air = c.createBufferSource(), f = c.createBiquadFilter(), g = c.createGain();
    air.buffer = b;
    f.type = 'bandpass'; f.Q.value = 1.2;
    f.frequency.setValueAtTime(250, t);
    f.frequency.exponentialRampToValueAtTime(1800, t + .8);
    g.gain.setValueAtTime(.0001, t);
    g.gain.exponentialRampToValueAtTime(.16, t + .7);
    g.gain.exponentialRampToValueAtTime(.0001, t + .88);
    air.connect(f); f.connect(g); g.connect(out);
    air.start(t);

    function tone(freq, at, level, length, type){
      var o = c.createOscillator(), v = c.createGain();
      o.type = type || 'sine';
      o.frequency.value = freq;
      v.gain.setValueAtTime(.0001, t + at);
      v.gain.exponentialRampToValueAtTime(level, t + at + .02);
      v.gain.exponentialRampToValueAtTime(.0001, t + at + length);
      o.connect(v); v.connect(out);
      o.start(t + at); o.stop(t + at + length + .05);
    }

    tone(98, .82, .55, 1.1);
    tone(196, .82, .22, .9, 'triangle');
    tone(587.33, .86, .3, 1.0); tone(1174.66, .86, .07, .6);
    tone(880, 1.08, .34, 1.5);  tone(1760, 1.08, .08, .8);
  }

  function play(done){
    var c = soundOn() ? audio() : null;
    root.classList.remove('intro-end');
    root.classList.add('intro-on');
    requestAnimationFrame(function(){ root.classList.add('intro-play'); });
    if(c && c.state === 'running'){
      compose(c, c.currentTime + .03);
      store('sessionStorage', 'mv-heard', '1');
    }
    var over = false;
    function end(){
      if(over){ return; }
      over = true;
      if(done){ done(); return; }       // the next page takes over
      root.classList.add('intro-end');
      setTimeout(function(){ root.classList.remove('intro-on', 'intro-play', 'intro-end'); }, 400);
    }
    setTimeout(end, LENGTH);
    return end;
  }

  window.MobiVitaIntro = {compose: compose, length: LENGTH};

  var skip = null;

  if(!calm() && !store('sessionStorage', 'mv-seen')){
    store('sessionStorage', 'mv-seen', '1');
    skip = play();
  }

  document.addEventListener('DOMContentLoaded', function(){

    var layer = document.querySelector('.intro');
    if(layer){ layer.addEventListener('click', function(){ if(skip){ skip(); } }); }

    var button = document.querySelector('.sound-toggle');
    if(button){
      button.setAttribute('aria-pressed', String(soundOn()));
      button.addEventListener('click', function(){
        var on = !soundOn();
        store('localStorage', 'mv-sound', on ? 'on' : 'off');
        button.setAttribute('aria-pressed', String(on));
      });
    }

    document.querySelectorAll('form.login-form, form.mobile-form').forEach(function(form){
      form.addEventListener('submit', function(event){

        var c = soundOn() && !calm() && !store('sessionStorage', 'mv-heard') ? audio() : null;
        if(!c || !window.fetch){ return; }      // plain login

        event.preventDefault();
        c.resume();                             // allowed: the user just tapped

        fetch(form.action, {method: 'POST', body: new FormData(form), credentials: 'same-origin'})
          .then(function(r){
            if(!r.ok || !r.redirected){ form.submit(); return; }   // shows the error message
            skip = play(function(){ location.href = r.url; });
          })
          .catch(function(){ form.submit(); });
      });
    });
  });
})();
