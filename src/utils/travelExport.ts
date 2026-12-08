import { categories, costLabels, unitCosts, yuan, type Plan, type Scope } from './travel';

function exportSections(scope: Scope, plan: Plan) {
  const budget = plan.budget;
  if (!budget) throw new Error('请先确认行程并计算预算。');
  return [
    { title: scope.city + '旅行行程', lines: [
      scope.startDate + ' · ' + scope.days + ' 天 · ' + scope.travelers + ' 人',
      '团队参考预算 ' + yuan.format(budget.total) + ' · 人均 ' + yuan.format(budget.perPerson),
      ...Object.entries(budget.breakdown).map(([key, amount]) => costLabels[key as keyof typeof costLabels] + ' ' + yuan.format(amount)),
      '费用来源 ' + Object.entries(budget.provenance).map(([key, value]) => key + ' ' + yuan.format(value)).join(' · '),
      ...plan.issues.filter(issue => issue.severity === 'blocking').map(issue => issue.message),
    ] },
    ...plan.days.map((day, index) => ({
      title: '第 ' + (index + 1) + ' 天 · ' + day.date + ' · ' + yuan.format(budget.daily[index]),
      lines: day.stops.flatMap((stop, position) => [
        (position + 1) + '. ' + stop.name + ' · ' + categories[stop.category] + ' · ' + yuan.format(stop.cost ?? day.timing?.[position]?.quote ?? unitCosts[stop.category]) + '/人',
        stop.address,
        ...(day.legs[position] ? [day.legs[position].source === '高德路线' && day.legs[position].minutes !== null
          ? '至下一站约 ' + day.legs[position].minutes + ' 分钟' : '至下一站暂无道路路线'] : []),
      ]).filter(Boolean),
    })),
  ];
}

export function printTravel(scope: Scope, plan: Plan) {
  const preview = window.open('', '_blank');
  if (!preview) throw new Error('打印窗口被浏览器拦截。');
  preview.opener = null;
  const doc = preview.document;
  const style = doc.createElement('style');
  style.textContent = '@page{size:A4;margin:16mm}body{font:14px/1.5 system-ui,sans-serif;color:#153b37;max-width:210mm;margin:auto}h1,h2{break-after:avoid}p{margin:3px 0;overflow-wrap:anywhere}section{margin:0 0 16px}@media print{button{display:none}}';
  doc.head.append(style);
  doc.title = scope.city + '旅行行程';
  const button = doc.createElement('button');
  button.textContent = '打印 / 保存 PDF';
  button.onclick = () => preview.print();
  doc.body.append(button);
  exportSections(scope, plan).forEach(({ title, lines }, index) => {
    const section = doc.createElement('section');
    const heading = doc.createElement(index ? 'h2' : 'h1');
    heading.textContent = title;
    section.append(heading);
    lines.forEach(line => {
      const paragraph = doc.createElement('p');
      paragraph.textContent = line;
      section.append(paragraph);
    });
    doc.body.append(section);
  });
}

export function downloadTravel(scope: Scope, plan: Plan) {
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  if (!ctx) throw new Error('当前浏览器无法生成图片。');
  const width = 900;
  function wrap(text: string, font: string) {
    ctx!.font = font;
    const lines: string[] = [];
    let line = '';
    for (const character of text) {
      if (ctx!.measureText(line + character).width > width - 96) {
        lines.push(line);
        line = '';
      }
      line += character;
    }
    return [...lines, line];
  }
  const rows = exportSections(scope, plan).flatMap(section => [
    ...wrap(section.title, 'bold 27px system-ui').map(line => ({ line, font: 'bold 27px system-ui', height: 46 })),
    ...section.lines.flatMap(text => wrap(text, '19px system-ui').map(line => ({ line, font: '19px system-ui', height: 30 }))),
    { line: '', font: '19px system-ui', height: 23 },
  ]);
  canvas.width = width;
  canvas.height = 72 + rows.reduce((height, row) => height + row.height, 0);
  ctx.fillStyle = '#fff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = '#153b37';
  ctx.textBaseline = 'top';
  let y = 36;
  for (const row of rows) {
    ctx.font = row.font;
    ctx.fillText(row.line, 48, y);
    y += row.height;
  }
  canvas.toBlob(blob => {
    if (!blob) return;
    const link = document.createElement('a');
    link.download = scope.city.replace(/[\\/:*?"<>|]/g, '_') + '-行程.png';
    link.href = URL.createObjectURL(blob);
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }, 'image/png');
}
