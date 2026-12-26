// H3 单段帧数上限矩阵（2026-12-26 实测）：按 ref_videos × 显卡
import { h3MaxSegmentForInstance, hasRefVideoInput, countRefImages } from '../src/store.js';
let passed=0, failed=0; const failures=[];
function check(name, ok, detail=''){ if(ok){passed++;console.log('  ok  ',name);} else {failed++;failures.push(name);console.log('  FAIL',name,detail);} }
const g=(len,ref)=>({
  '100':{class_type:'MiniMaxH3ReferenceToVideo',inputs:{length:len,...(ref?{'ref_videos.ref_video_0':['200',0]}:{})}},
  '200':{class_type:'LoadVideo',inputs:{file:'a.mp4'}},
  '1900':{class_type:'PrimitiveInt',inputs:{value:4}},
  '1240':{class_type:'BasicScheduler',inputs:{steps:['1900',0]}},
});
check('带 ref_videos 4070 ≤141', h3MaxSegmentForInstance(g(158,true),'4070',4)===141);
check('带 ref_videos 5060ti ≤175', h3MaxSegmentForInstance(g(243,true),'5060ti',4)===175);
check('带 ref_videos 4060 ≤124', h3MaxSegmentForInstance(g(141,true),'4060',4)===124);
check('无 ref_videos 4070 4步 ≤277', h3MaxSegmentForInstance(g(243,false),'4070',4)===277);
check('无 ref_videos 5060ti 4步 ≤277（步数档）', h3MaxSegmentForInstance(g(300,false),'5060ti',4)===277);
check('hasRefVideoInput 识别', hasRefVideoInput(g(141,true))===true && hasRefVideoInput(g(141,false))===false);
const g4=g(141,true); g4['100'].inputs['ref_videos.ref_video_0']=['200',0]; g4['100'].inputs['ref_images.ref_image_0']=['201',0]; g4['100'].inputs['ref_images.ref_image_1']=['201',0]; g4['100'].inputs['ref_images.ref_image_2']=['201',0]; g4['100'].inputs['ref_images.ref_image_3']=['201',0];
check('多参考图 4070 ≤124', countRefImages(g4)===4 && h3MaxSegmentForInstance(g4,'4070',4)===124);
console.log(`\n═══ 结果：${passed} 通过，${failed} 失败 ═══`);
if(failed){console.log(failures.join('\n'));process.exit(1);}
