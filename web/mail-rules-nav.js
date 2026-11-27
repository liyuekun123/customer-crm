"use strict";
(async()=>{const link=document.getElementById("mailRulesAuditLink");if(!link)return;
try{const res=await fetch("/api/admin/mail-gates?days=1&page=1&page_size=1",
{credentials:"same-origin",cache:"no-store"});if(res.ok)link.style.display="inline-flex";}catch(_){/* offline/unauthenticated: hidden */}})();
