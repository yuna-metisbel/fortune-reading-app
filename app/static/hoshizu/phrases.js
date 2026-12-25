(() => {
  const segmenter = typeof Intl.Segmenter === 'function'
    ? new Intl.Segmenter('ja', {granularity:'word'}) : null;
  function phrases(text) {
    if (!segmenter) return [text];
    const groups = [];
    for (const {segment} of segmenter.segment(text)) {
      if (groups.length && /^(は|も|が|を|に|の|と|へ|で|から|まで|より|ほど|な|て|た|し|する|ます|です|たい|、|。|」|！|？)$/.test(segment))
        groups[groups.length - 1] += segment;
      else groups.push(segment);
    }
    return groups;
  }
  function balanced(text) {
    if (text.length < 8) return [text];
    const groups = phrases(text);
    const comma = text.indexOf('、');
    if (comma>=3 && Math.abs(comma*2+1-text.length)<=3) return [text.slice(0,comma+1),text.slice(comma+1)];
    let best = [text], score = Infinity;
    for (let i=1; i<groups.length; i++) {
      const a=groups.slice(0,i).join(''), b=groups.slice(i).join('');
      if (Math.min(a.length,b.length)<3 || /[「（]$/.test(a)) continue;
      const cost = Math.abs(a.length-b.length) - (/[、はをがにでとてのも]$/.test(a) ? 2 : 0);
      if (cost<score) { best=[a,b]; score=cost; }
    }
    return best;
  }
  document.querySelectorAll('.topic-line, .type-advice p, .type-advice strong').forEach(el=>{
    const text=el.textContent.trim();
    const card=el.classList.contains('topic-line');
    const clean=text.replaceAll('｜','');
    let parts=card ? (text.includes('｜') ? text.split('｜') : balanced(clean)) : phrases(clean);
    el.replaceChildren();
    for (const part of parts) {
      const span=document.createElement('span');
      if (card) {
        for(const phrase of phrases(part)){
          const word=document.createElement('i');
          word.textContent=phrase;
          span.append(word);
        }
      } else span.textContent=part;
      el.append(span);
    }
  });
})();
