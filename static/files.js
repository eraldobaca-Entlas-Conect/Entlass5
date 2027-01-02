/* Files in the home screen app.
 *
 * There a PDF or CSV would replace the app, and there is no back button. So
 * the file goes to the share sheet (save, print, send) and the app stays
 * open. In a normal browser the link is a plain download.
 */
(function(){
  'use strict';

  var standalone = navigator.standalone === true ||
    matchMedia('(display-mode: standalone)').matches;
  if(!standalone){ return; }

  var types = {pdf: 'application/pdf', csv: 'text/csv'};

  function load(link){
    if(!link.fileReady){
      link.fileReady = fetch(link.href, {credentials: 'same-origin'}).then(function(r){
        // Signed out meanwhile: the answer is the sign-in page, not the file.
        if(r.redirected){ location.href = '/'; }
        if(!r.ok || r.redirected){ throw new Error('no file'); }
        return r.blob();
      }).then(function(blob){
        var name = link.dataset.file;
        return new File([blob], name, {type: types[name.split('.').pop()] || blob.type});
      });
      link.fileReady.catch(function(){ link.fileReady = null; });
    }
    return link.fileReady;
  }

  function download(file){
    var a = document.createElement('a');
    a.href = URL.createObjectURL(file);
    a.download = file.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function(){ URL.revokeObjectURL(a.href); }, 60000);
  }

  document.querySelectorAll('a[data-file]').forEach(function(link){
    // Load invoices at once: the share sheet must open right after the tap.
    if(link.dataset.type){ load(link).catch(function(){}); }

    link.addEventListener('click', function(e){
      e.preventDefault();
      load(link).then(function(file){
        if(navigator.canShare && navigator.canShare({files: [file]})){
          return navigator.share({files: [file]}).catch(function(err){
            // AbortError: the sheet was closed on purpose.
            if(err.name !== 'AbortError'){ download(file); }
          });
        }
        download(file);
      }).catch(function(){
        alert('Die Datei konnte nicht geladen werden. Bitte noch einmal versuchen.');
      });
    });
  });
})();
