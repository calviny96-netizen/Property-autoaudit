'use client';

import { useCallback, useRef } from 'react';

/** Keep reads and edits in order within the mounted page. The API merges list edits across clients. */
export function usePreferenceQueue() {
  const tail = useRef(Promise.resolve());
  return useCallback(<T,>(work: () => Promise<T>) => {
    const result = tail.current.then(work);
    tail.current = result.then(() => {}, () => {});
    return result;
  }, []);
}
