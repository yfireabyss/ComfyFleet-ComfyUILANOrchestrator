// 派卡必须按工作流实际形态（帧数/ref_videos/ref_images）逐卡判定，不能盲按 target 标签
import * as s from '../src/store.js';
let passed=0,failed=0; const failures=[];
function check(n,ok,d=''){if(ok){passed++;console.log('  ok  ',n);}else{failed++;failures.push(n);console.log('  FAIL',n,d);}}
const multi=(len)=>({
  '100':{class_type:'MiniMaxH3ReferenceToVideo',inputs:{length:len,'ref_videos.ref_video_0':['200',0],
    'ref_images.ref_image_0':['201',0],'ref_images.ref_image_1':['201',0],'ref_images.ref_image_2':['201',0],'ref_images.ref_image_3':['201',0]}},
  '1900':{class_type:'PrimitiveInt',inputs:{value:4}},'1240':{class_type:'BasicScheduler',inputs:{steps:['1900',0]}},
});
for (const want of ['','4070','5060ti']) {
  const r=s.correctTargetInstanceForPrompt(multi(141),'video_short',want);
  check(`141帧+4图 want=${JSON.stringify(want)} → 5060ti`, r.instance==='5060ti', JSON.stringify(r));
}
const ok4070=s.correctTargetInstanceForPrompt(multi(124),'video_short','4070');
check('124帧+4图 want=4070 → 保持4070', ok4070.instance==='4070');
const noRef={...multi(243),'100':{class_type:'MiniMaxH3ReferenceToVideo',inputs:{length:243}}};
check('无ref_videos 243帧 4步 → 4070可跑', s.correctTargetInstanceForPrompt(noRef,'video_short','4070').instance==='4070');
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if(failed){console.log(failures.join('\n'));process.exit(1);}
