const origListen = require('node:net').Server.prototype.listen;
const origListenFn = origListen;
require('node:net').Server.prototype.listen = function(...args) {
  if (args.length === 1 && typeof args[0] === 'number') {
    return origListenFn.call(this, args[0], '0.0.0.0', ...args.slice(1));
  }
  return origListenFn.apply(this, args);
};
