/* 2026-12-11 Claude：一次触摸只算一次。
   手指按下时，WebKitGTK 先交给页面处理；页面要是当场把这个按钮重画掉了，或者处理得慢，手指抬起后浏览器
   还会在原来的位置补一组「鼠标」按下、松开、点击。「按下就算数」的按钮已经处理过这根手指，再来一组等于点了两次：
   开关开了又关（工具箱的「编辑排课」「排序删除」常常点了没反应），或者点到刚换上来的新按钮。
   所以手指按下时已经被页面接管的（preventDefault），紧跟着补来的这一组全部丢掉。靠 click 的普通按钮照旧。
   thinksmart-kiosk.py 把它放在每个本机页面的最前面，各页面不用自己处理。 */
(function () {
  'use strict';
  var GAP = 1000;      // 补来的这一组紧跟在抬手之后（真屏上量到 5～90 毫秒），给页面忙的时候留足余量
  var press = null, taken = false, at = -1e9, drop = false;
  function now() { return performance.now(); }
  function kill(e) { if (e.cancelable) e.preventDefault(); e.stopImmediatePropagation(); }
  function lift(e) {
    if (e.pointerType === 'mouse') { if (drop) kill(e); return; }
    if (press) { taken = press.defaultPrevented; press = null; }
    at = now();
  }
  addEventListener('pointerdown', function (e) {
    if (e.pointerType !== 'mouse') { press = e; taken = drop = false; at = now(); return; }
    if (press) { taken = press.defaultPrevented; press = null; }
    drop = taken && now() - at < GAP;
    taken = false;
    if (drop) kill(e);
  }, true);
  addEventListener('pointerup', lift, true);
  addEventListener('pointercancel', lift, true);
  ['mousedown', 'mouseup', 'click'].forEach(function (type) {
    addEventListener(type, function (e) {
      if (drop && e.isTrusted && now() - at < 2 * GAP) kill(e);
      if (type === 'click') drop = false;
    }, true);
  });
})();
