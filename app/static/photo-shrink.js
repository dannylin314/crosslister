/* Shrink big phone photos IN THE BROWSER before upload.
   The app caps uploaded images at 2048px (media.PROCESSED_MAX_EDGE_PX), so
   sending full-res (~3MB each) just wastes 10-20s on the network from a phone.
   Downscaling to <=2048px re-encoded as high-quality JPEG cuts each to well under
   a megabyte while keeping the full 2048px platform image. MAX_EDGE must stay >=
   the server cap, or it (not the server) becomes the binding limit. A canvas has
   no EXIF, so this also strips GPS/device data before it ever leaves the phone.
   Anything that fails resolves to the ORIGINAL file so an upload is never blocked. */
window.CLShrink = (function () {
  var MAX_EDGE = 2048, QUALITY = 0.92;

  function shrinkOne(file) {
    return new Promise(function (resolve) {
      if (!file.type || file.type.indexOf('image/') !== 0) { resolve(file); return; }
      var toBlob = function (bitmap, w, h) {
        try {
          var scale = Math.min(1, MAX_EDGE / Math.max(w, h));
          var cw = Math.max(1, Math.round(w * scale)), ch = Math.max(1, Math.round(h * scale));
          var canvas = document.createElement('canvas');
          canvas.width = cw; canvas.height = ch;
          canvas.getContext('2d').drawImage(bitmap, 0, 0, cw, ch);
          if (bitmap.close) bitmap.close();
          canvas.toBlob(function (blob) {
            if (!blob || blob.size >= file.size) { resolve(file); return; }  // no gain
            var name = file.name.replace(/\.[^.]+$/, '') + '.jpg';
            resolve(new File([blob], name, { type: 'image/jpeg', lastModified: file.lastModified || Date.now() }));
          }, 'image/jpeg', QUALITY);
        } catch (err) { resolve(file); }
      };
      if (window.createImageBitmap) {
        createImageBitmap(file, { imageOrientation: 'from-image' })
          .then(function (bm) { toBlob(bm, bm.width, bm.height); })
          .catch(function () { imgFallback(); });
      } else { imgFallback(); }
      function imgFallback() {
        var url = URL.createObjectURL(file), im = new Image();
        im.onload = function () { toBlob(im, im.naturalWidth, im.naturalHeight); URL.revokeObjectURL(url); };
        im.onerror = function () { URL.revokeObjectURL(url); resolve(file); };
        im.src = url;
      }
    });
  }

  function shrinkFiles(files) { return Promise.all(Array.prototype.map.call(files, shrinkOne)); }

  // Swap shrunk files back into a file input via DataTransfer. Returns false if
  // the browser doesn't support it (then the originals are uploaded).
  function swapInto(input, files) {
    try {
      var dt = new DataTransfer();
      files.forEach(function (f) { dt.items.add(f); });
      input.files = dt.files;
      return true;
    } catch (e) { return false; }
  }

  return { shrinkFiles: shrinkFiles, swapInto: swapInto };
})();
