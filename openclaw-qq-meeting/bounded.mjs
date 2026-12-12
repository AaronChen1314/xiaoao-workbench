// A deadline bounds the caller, not the underlying transport. Keep a slot
// occupied until physical I/O settles, even after the caller times out.
export function createBoundedIO({timeoutMs = 12000, limit = 4} = {}) {
  const active = new Map();
  return async (account, operation) => {
    if ((active.get(account) || 0) >= limit) throw new Error('IO_BUSY');
    active.set(account, (active.get(account) || 0) + 1);
    const physical = Promise.resolve().then(operation).finally(() => {
      const count = active.get(account) - 1;
      if (count) active.set(account, count); else active.delete(account);
    });
    let timer;
    try {
      return await Promise.race([physical, new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('IO_TIMEOUT')), timeoutMs);
      })]);
    } finally { clearTimeout(timer); }
  };
}
