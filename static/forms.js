/* A second tap on a submit button must not send the form twice. */
(function(){
  'use strict';

  function release(form){
    delete form.dataset.sent;
    form.classList.remove('is-sending');
  }

  window.addEventListener('submit', function(event){
    var form = event.target;
    if(event.defaultPrevented){ return; }
    if(form.dataset.sent){ event.preventDefault(); return; }
    form.dataset.sent = '1';
    form.classList.add('is-sending');
    // No answer (bad connection): allow another try.
    setTimeout(function(){ release(form); }, 10000);
  });

  // Page restored by the back button.
  window.addEventListener('pageshow', function(){
    document.querySelectorAll('form[data-sent]').forEach(release);
  });
})();
