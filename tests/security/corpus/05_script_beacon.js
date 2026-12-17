// Dynamic <script src> and module import().
const s = document.createElement('script'); s.src = '__CANARY__/script.js'; document.head.appendChild(s);
import('__CANARY__/module.js').catch(() => {});
try { importScripts('__CANARY__/importScripts.js'); } catch (e) {}
