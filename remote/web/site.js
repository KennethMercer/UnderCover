"use strict";
// UnderCover's landing page. The page asks nothing of any server: the release (version, file, size, SHA-256, the download link)
// is written into index.html by installer/bake_landing.py when a release is built. This script only says, on a phone or a Mac,
// that UnderCover is for a Windows PC.

function notWindows() {
  const p = (navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || "").toLowerCase();
  const windows = /win/.test(p) && !/darwin|mac/.test(p);
  const phone = /android|iphone|ipad|mobile/.test((navigator.userAgent || "").toLowerCase());
  document.getElementById("not-windows").hidden = windows && !phone;
  document.getElementById("unsigned").hidden = !(windows && !phone);   // (the warning is noise where there's nothing to download)
}

notWindows();
