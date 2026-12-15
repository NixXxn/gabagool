#!/usr/bin/env python3
"""Read-only Gabagool counterfactual price replay. Python 3.9+, standard library only.
Default input: embedded 2026-12-15 Europe/Vienna settled positions. Optional --log.
Historical price observations are NOT historical executable order-book snapshots.
"""
import argparse, bisect, csv, datetime as dt, json, math, os, re, statistics, time, collections
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen, Request
from urllib.parse import urlencode, quote
from zoneinfo import ZoneInfo

EMBEDDED = json.loads('[{"id":"7804566","slug":"hype-updown-15m-1797289200","winner":"YES","actual":0.2375,"settled":1797290338.672,"expiry":1797290100,"duration":900,"events":[[1797289770.137,"buy","NO",5.0,0.5225],[1797289806.451,"buy","YES",5.0,0.43]]},{"id":"7805547","slug":"eth-updown-15m-1797293700","winner":"NO","actual":0.2376,"settled":1797294700.389,"expiry":1797294600,"duration":900,"events":[[1797294360.293,"buy","YES",5.0,0.5425],[1797294374.751,"buy","NO",5.0,0.41]]},{"id":"7805682","slug":"bnb-updown-15m-1797295500","winner":"NO","actual":-0.0618,"settled":1797296605.124,"expiry":1797296400,"duration":900,"events":[[1797296012.317,"buy","NO",5.0,0.6224],[1797296041.387,"sell","NO",5.0,-0.0618]]},{"id":"7805893","slug":"xrp-updown-15m-1797296400","winner":"YES","actual":0.2375,"settled":1797297469.309,"expiry":1797297300,"duration":900,"events":[[1797297116.512,"buy","YES",5.0,0.5125],[1797297123.737,"buy","NO",5.0,0.44]]},{"id":"7806005","slug":"xrp-updown-15m-1797297300","winner":"NO","actual":0.2499,"settled":1797298374.509,"expiry":1797298200,"duration":900,"events":[[1797298063.193,"buy","NO",5.26,0.5025],[1797298085.128,"buy","YES",5.26,0.45]]},{"id":"7806017","slug":"eth-updown-15m-1797297300","winner":"NO","actual":0.2375,"settled":1797298417.99,"expiry":1797298200,"duration":900,"events":[[1797297975.584,"buy","NO",5.0,0.5225],[1797297982.975,"buy","YES",5.0,0.43]]},{"id":"7805915","slug":"xrp-updown-1h-1797296400","winner":"YES","actual":-0.5725,"settled":1797300180.374,"expiry":1797300000,"duration":3600,"events":[[1797299586.634,"buy","NO",5.0,0.5125],[1797299601.026,"buy","YES",3.55,0.44]]},{"id":"7806267","slug":"xrp-updown-15m-1797300000","winner":"YES","actual":-2.51,"settled":1797300906.552,"expiry":1797300900,"duration":900,"events":[[1797300157.622,"buy","NO",5.0,0.5025]]},{"id":"7806361","slug":"sol-updown-15m-1797300900","winner":"YES","actual":0.2375,"settled":1797302012.821,"expiry":1797301800,"duration":900,"events":[[1797301486.359,"buy","NO",5.0,0.4925],[1797301500.623,"buy","YES",5.0,0.46]]},{"id":"7806537","slug":"sol-updown-15m-1797302700","winner":"NO","actual":0.2375,"settled":1797303607.13,"expiry":1797303600,"duration":900,"events":[[1797303269.667,"buy","NO",5.0,0.4825],[1797303305.606,"buy","YES",5.0,0.47]]},{"id":"7807953","slug":"doge-updown-15m-1797310800","winner":"NO","actual":0.025,"settled":1797311727.699,"expiry":1797311700,"duration":900,"events":[[1797311513.014,"buy","NO",5.0,0.5025],[1797311534.87,"sell","NO",5.0,-0.2125],[1797311549.372,"buy","YES",5.0,0.4925],[1797311599.375,"buy","NO",5.0,0.46]]},{"id":"7809671","slug":"xrp-updown-15m-1797313500","winner":"NO","actual":0.2375,"settled":1797314588.625,"expiry":1797314400,"duration":900,"events":[[1797314080.944,"buy","YES",5.0,0.5225],[1797314102.441,"buy","NO",5.0,0.43]]},{"id":"7809827","slug":"btc-updown-1h-1797314400","winner":"NO","actual":0.2375,"settled":1797318006.161,"expiry":1797318000,"duration":3600,"events":[[1797314499.948,"buy","NO",5.0,0.4925],[1797314609.036,"buy","YES",5.0,0.46]]},{"id":"7811133","slug":"doge-updown-5m-1797320100","winner":"NO","actual":0.2375,"settled":1797320534.71,"expiry":1797320400,"duration":300,"events":[[1797320277.165,"buy","NO",5.0,0.5325],[1797320284.935,"buy","YES",5.0,0.42]]},{"id":"7811321","slug":"hype-updown-5m-1797321000","winner":"NO","actual":0.2379,"settled":1797321491.945,"expiry":1797321300,"duration":300,"events":[[1797321173.294,"buy","NO",5.0,0.4124],[1797321181.444,"buy","YES",5.0,0.54]]},{"id":"7811263","slug":"sol-updown-15m-1797320700","winner":"NO","actual":-5.025,"settled":1797321641.913,"expiry":1797321600,"duration":900,"events":[[1797320865.534,"buy","YES",5.0,0.5025],[1797320873.579,"buy","YES",5.0,0.5025]]},{"id":"7811416","slug":"xrp-updown-5m-1797321600","winner":"NO","actual":0.2376,"settled":1797322022.861,"expiry":1797321900,"duration":300,"events":[[1797321606.297,"buy","NO",5.0,0.4625],[1797321624.72,"buy","YES",5.0,0.49]]},{"id":"7811575","slug":"hype-updown-5m-1797322800","winner":"NO","actual":0.2375,"settled":1797323210.273,"expiry":1797323100,"duration":300,"events":[[1797322803.9,"buy","NO",5.0,0.4825],[1797322821.305,"buy","YES",5.0,0.47]]},{"id":"7811516","slug":"sol-updown-15m-1797322500","winner":"NO","actual":-0.4096,"settled":1797323400.3,"expiry":1797323400,"duration":900,"events":[[1797322828.748,"buy","NO",5.0,0.6523],[1797322837.277,"buy","YES",2.84,0.3],[1797322845.699,"buy","YES",5.0,0.2619]]},{"id":"7811523","slug":"hype-updown-15m-1797322500","winner":"NO","actual":-0.6618,"settled":1797323418.976,"expiry":1797323400,"duration":900,"events":[[1797323252.129,"buy","YES",5.0,0.6224],[1797323276.938,"sell","YES",5.0,-0.6618]]},{"id":"7811513","slug":"xrp-updown-15m-1797322500","winner":"NO","actual":-0.383,"settled":1797323458.76,"expiry":1797323400,"duration":900,"events":[[1797322770.027,"buy","NO",5.0,0.7021],[1797322846.034,"buy","YES",2.65,0.25],[1797323209.265,"buy","YES",5.0,0.2418]]},{"id":"7812151","slug":"hype-updown-5m-1797324000","winner":"NO","actual":0.1264,"settled":1797324308.612,"expiry":1797324300,"duration":300,"events":[[1797324025.16,"buy","YES",5.0,0.6722],[1797324041.326,"sell","YES",5.0,-0.1111],[1797324112.416,"buy","YES",5.0,0.5025],[1797324136.377,"buy","NO",5.0,0.45]]},{"id":"7813337","slug":"xrp-updown-5m-1797325800","winner":"YES","actual":0.4764,"settled":1797326146.976,"expiry":1797326100,"duration":300,"events":[[1797325924.015,"buy","NO",10.0,0.3824],[1797325932.055,"buy","YES",10.0,0.57]]},{"id":"7814194","slug":"bnb-updown-15m-1797327000","winner":"NO","actual":0.2409,"settled":1797327929.339,"expiry":1797327900,"duration":900,"events":[[1797327572.689,"buy","NO",5.0,0.7618],[1797327669.662,"buy","YES",5.0,0.19]]},{"id":"7814253","slug":"doge-updown-5m-1797327600","winner":"YES","actual":0.2375,"settled":1797327988.185,"expiry":1797327900,"duration":300,"events":[[1797327693.392,"buy","NO",5.0,0.5125],[1797327717.245,"buy","YES",5.0,0.44]]},{"id":"7813149","slug":"btc-updown-1h-1797325200","winner":"YES","actual":0.475,"settled":1797328805.422,"expiry":1797328800,"duration":3600,"events":[[1797325239.436,"buy","YES",5.0,0.5025],[1797325247.937,"buy","YES",5.0,0.5025],[1797325264.124,"buy","NO",10.0,0.45]]},{"id":"7814534","slug":"xrp-updown-5m-1797328500","winner":"YES","actual":0.2375,"settled":1797328866.318,"expiry":1797328800,"duration":300,"events":[[1797328674.88,"buy","YES",5.0,0.4925],[1797328683.194,"buy","NO",5.0,0.46]]},{"id":"7814530","slug":"hype-updown-5m-1797328500","winner":"YES","actual":0.4754,"settled":1797328947.841,"expiry":1797328800,"duration":300,"events":[[1797328659.418,"buy","YES",10.0,0.4425],[1797328667.57,"buy","NO",10.0,0.51]]},{"id":"7814822","slug":"doge-updown-5m-1797329100","winner":"NO","actual":0.2375,"settled":1797329488.816,"expiry":1797329400,"duration":300,"events":[[1797329106.185,"buy","NO",5.0,0.5125],[1797329115.547,"buy","YES",5.0,0.44]]},{"id":"7814820","slug":"sol-updown-5m-1797329100","winner":"NO","actual":1.6644,"settled":1797329506.153,"expiry":1797329400,"duration":300,"events":[[1797329114.352,"buy","NO",10.0,0.6523],[1797329123.072,"buy","YES",6.04,0.3]]},{"id":"7814823","slug":"eth-updown-5m-1797329100","winner":"NO","actual":0.2375,"settled":1797329506.185,"expiry":1797329400,"duration":300,"events":[[1797329194.805,"buy","NO",5.0,0.5025],[1797329202.848,"buy","YES",5.0,0.45]]},{"id":"7814853","slug":"hype-updown-5m-1797329400","winner":"YES","actual":0.2375,"settled":1797329814.508,"expiry":1797329700,"duration":300,"events":[[1797329548.142,"buy","YES",5.0,0.5325],[1797329556.268,"buy","NO",5.0,0.42]]},{"id":"7814902","slug":"xrp-updown-5m-1797330000","winner":"YES","actual":0.4755,"settled":1797330365.458,"expiry":1797330300,"duration":300,"events":[[1797330108.358,"buy","YES",10.0,0.5725],[1797330116.392,"buy","NO",10.0,0.38]]},{"id":"7814925","slug":"bnb-updown-5m-1797330600","winner":"YES","actual":0.2376,"settled":1797330902.563,"expiry":1797330900,"duration":300,"events":[[1797330620.18,"buy","YES",5.0,0.5425],[1797330710.051,"buy","NO",5.0,0.41]]},{"id":"7814928","slug":"sol-updown-5m-1797330600","winner":"YES","actual":0.4754,"settled":1797330902.625,"expiry":1797330900,"duration":300,"events":[[1797330750.18,"buy","YES",10.0,0.5625],[1797330758.308,"buy","NO",10.0,0.39]]},{"id":"7814937","slug":"hype-updown-5m-1797330600","winner":"YES","actual":0.2375,"settled":1797330985.063,"expiry":1797330900,"duration":300,"events":[[1797330718.536,"buy","YES",5.0,0.4825],[1797330759.475,"buy","NO",5.0,0.47]]},{"id":"7814955","slug":"sol-updown-5m-1797331200","winner":"YES","actual":0.2375,"settled":1797331564.201,"expiry":1797331500,"duration":300,"events":[[1797331247.534,"buy","YES",5.0,0.5125],[1797331296.869,"buy","NO",5.0,0.44]]},{"id":"7815119","slug":"btc-updown-5m-1797331800","winner":"YES","actual":0.2375,"settled":1797332110.718,"expiry":1797332100,"duration":300,"events":[[1797331891.774,"buy","YES",5.0,0.5225],[1797331924.155,"buy","NO",5.0,0.43]]},{"id":"7815052","slug":"doge-updown-15m-1797331500","winner":"YES","actual":0.2385,"settled":1797332514.882,"expiry":1797332400,"duration":900,"events":[[1797332037.472,"buy","YES",5.0,0.6423],[1797332045.839,"buy","NO",5.0,0.31]]},{"id":"7815208","slug":"doge-updown-5m-1797332700","winner":"YES","actual":0.475,"settled":1797333078.468,"expiry":1797333000,"duration":300,"events":[[1797332731.48,"buy","YES",10.0,0.5025],[1797332796.799,"buy","NO",10.0,0.45]]},{"id":"7815272","slug":"xrp-updown-5m-1797333300","winner":"NO","actual":-2.9621,"settled":1797333631.921,"expiry":1797333600,"duration":300,"events":[[1797333475.885,"buy","YES",5.0,0.5924]]},{"id":"7815278","slug":"doge-updown-5m-1797333300","winner":"NO","actual":-4.6248,"settled":1797333810.512,"expiry":1797333600,"duration":300,"events":[[1797333476.521,"buy","YES",10.0,0.4625]]},{"id":"7815270","slug":"sol-updown-15m-1797333300","winner":"YES","actual":0.4772,"settled":1797334363.335,"expiry":1797334200,"duration":900,"events":[[1797333655.098,"buy","NO",5.0,0.6523],[1797333671.946,"buy","NO",5.0,0.6523],[1797333688.458,"buy","YES",10.0,0.3]]},{"id":"7815280","slug":"hype-updown-15m-1797333300","winner":"YES","actual":0.2376,"settled":1797334387.485,"expiry":1797334200,"duration":900,"events":[[1797334017.827,"buy","YES",5.0,0.5425],[1797334025.889,"buy","NO",5.0,0.41]]},{"id":"7815405","slug":"btc-updown-5m-1797334500","winner":"NO","actual":-0.0956,"settled":1797334869.378,"expiry":1797334800,"duration":300,"events":[[1797334664.372,"buy","NO",5.0,0.7691],[1797334681.377,"sell","NO",5.0,-0.0956]]},{"id":"7815417","slug":"doge-updown-5m-1797334800","winner":"NO","actual":-2.1249,"settled":1797335169.066,"expiry":1797335100,"duration":300,"events":[[1797334827.296,"buy","YES",5.0,0.4725],[1797334835.73,"buy","YES",5.0,0.4925],[1797334884.711,"buy","NO",5.09,0.47]]},{"id":"7815397","slug":"btc-updown-15m-1797334200","winner":"NO","actual":0.2375,"settled":1797335275.353,"expiry":1797335100,"duration":900,"events":[[1797334664.847,"buy","NO",5.0,0.5125],[1797334770.367,"buy","YES",5.0,0.44]]},{"id":"7815386","slug":"sol-updown-15m-1797334200","winner":"NO","actual":0.4009,"settled":1797335275.392,"expiry":1797335100,"duration":900,"events":[[1797334947.908,"buy","YES",8.44,0.5025],[1797334955.964,"buy","NO",8.44,0.45]]},{"id":"7815503","slug":"xrp-updown-5m-1797335400","winner":"NO","actual":0.2375,"settled":1797335759.831,"expiry":1797335700,"duration":300,"events":[[1797335408.505,"buy","NO",5.0,0.5325],[1797335417.207,"buy","YES",5.0,0.42]]},{"id":"7815509","slug":"eth-updown-5m-1797335700","winner":"YES","actual":0.2375,"settled":1797336124.57,"expiry":1797336000,"duration":300,"events":[[1797335822.19,"buy","NO",5.0,0.5025],[1797335830.393,"buy","YES",5.0,0.45]]},{"id":"7815532","slug":"hype-updown-5m-1797336000","winner":"YES","actual":0.4752,"settled":1797336316.613,"expiry":1797336300,"duration":300,"events":[[1797336132.791,"buy","YES",10.0,0.5425],[1797336206.131,"buy","NO",10.0,0.41]]},{"id":"7815522","slug":"xrp-updown-5m-1797336000","winner":"YES","actual":-3.8019,"settled":1797336374.87,"expiry":1797336300,"duration":300,"events":[[1797336015.938,"buy","NO",9.0,0.4224]]},{"id":"7815531","slug":"hype-updown-15m-1797336000","winner":"NO","actual":0.4263,"settled":1797337093.229,"expiry":1797336900,"duration":900,"events":[[1797336333.933,"buy","YES",5.0,0.6124],[1797336398.98,"buy","YES",5.0,0.6224],[1797336447.879,"buy","NO",10.0,0.34]]},{"id":"7815643","slug":"doge-updown-5m-1797337200","winner":"NO","actual":0.2377,"settled":1797337589.124,"expiry":1797337500,"duration":300,"events":[[1797337203.922,"buy","NO",5.0,0.5625],[1797337237.074,"buy","YES",5.0,0.39]]},{"id":"7815620","slug":"xrp-updown-15m-1797336900","winner":"YES","actual":0.2375,"settled":1797337807.561,"expiry":1797337800,"duration":900,"events":[[1797337587.948,"buy","YES",5.0,0.5025],[1797337596.314,"buy","NO",5.0,0.45]]},{"id":"7815651","slug":"sol-updown-5m-1797337500","winner":"YES","actual":0.2376,"settled":1797337900.101,"expiry":1797337800,"duration":300,"events":[[1797337636.116,"buy","YES",5.0,0.4625],[1797337644.173,"buy","NO",5.0,0.49]]},{"id":"7815676","slug":"eth-updown-5m-1797337800","winner":"YES","actual":-2.8623,"settled":1797338140.401,"expiry":1797338100,"duration":300,"events":[[1797337930.911,"buy","NO",5.0,0.5725]]},{"id":"7815682","slug":"hype-updown-5m-1797338100","winner":"NO","actual":0.2376,"settled":1797338588.362,"expiry":1797338400,"duration":300,"events":[[1797338197.198,"buy","YES",5.0,0.5425],[1797338285.398,"buy","NO",5.0,0.41]]},{"id":"7815675","slug":"eth-updown-15m-1797337800","winner":"YES","actual":0.238,"settled":1797338709.433,"expiry":1797338700,"duration":900,"events":[[1797337824.92,"buy","YES",5.0,0.6024],[1797337995.738,"buy","NO",5.0,0.35]]},{"id":"7815535","slug":"eth-updown-1h-1797336000","winner":"YES","actual":0.2379,"settled":1797339609.047,"expiry":1797339600,"duration":3600,"events":[[1797336056.839,"buy","YES",5.0,0.5924],[1797336073.822,"buy","NO",5.0,0.36]]},{"id":"7815834","slug":"hype-updown-5m-1797339300","winner":"NO","actual":-5.4248,"settled":1797339731.374,"expiry":1797339600,"duration":300,"events":[[1797339446.273,"buy","YES",10.0,0.5425]]},{"id":"7815857","slug":"sol-updown-15m-1797339600","winner":"NO","actual":0.2377,"settled":1797340733.9,"expiry":1797340500,"duration":900,"events":[[1797340366.176,"buy","YES",5.0,0.4425],[1797340374.274,"buy","NO",5.0,0.51]]},{"id":"7816449","slug":"doge-updown-5m-1797340500","winner":"YES","actual":0.2856,"settled":1797340828.816,"expiry":1797340800,"duration":300,"events":[[1797340628.554,"buy","YES",6.0,0.4024],[1797340645.02,"buy","NO",6.0,0.55]]},{"id":"7816866","slug":"btc-updown-5m-1797341100","winner":"YES","actual":0.2381,"settled":1797341587.499,"expiry":1797341400,"duration":300,"events":[[1797341191.188,"buy","YES",5.0,0.5624],[1797341207.314,"buy","NO",5.0,0.39]]},{"id":"7816989","slug":"xrp-updown-5m-1797341400","winner":"NO","actual":-4.1242,"settled":1797341788.35,"expiry":1797341700,"duration":300,"events":[[1797341405.656,"buy","YES",10.0,0.4124]]},{"id":"7816993","slug":"btc-updown-5m-1797341400","winner":"NO","actual":0.2431,"settled":1797341901.403,"expiry":1797341700,"duration":300,"events":[[1797341414.697,"buy","NO",5.0,0.6614],[1797341431.322,"buy","YES",5.0,0.29]]},{"id":"7817008","slug":"xrp-updown-5m-1797341700","winner":"NO","actual":0.2376,"settled":1797342036.553,"expiry":1797342000,"duration":300,"events":[[1797341851.741,"buy","NO",5.0,0.5425],[1797341868.191,"buy","YES",5.0,0.41]]},{"id":"7816991","slug":"sol-updown-15m-1797341400","winner":"NO","actual":0.2375,"settled":1797342555.417,"expiry":1797342300,"duration":900,"events":[[1797342146.359,"buy","YES",5.0,0.5225],[1797342154.418,"buy","NO",5.0,0.43]]},{"id":"7815877","slug":"btc-updown-1h-1797339600","winner":"NO","actual":0.2375,"settled":1797343316.834,"expiry":1797343200,"duration":3600,"events":[[1797342846.089,"buy","NO",5.0,0.5125],[1797343013.02,"buy","YES",5.0,0.44]]},{"id":"7817864","slug":"xrp-updown-5m-1797343200","winner":"NO","actual":0.2375,"settled":1797343542.788,"expiry":1797343500,"duration":300,"events":[[1797343266.91,"buy","NO",5.0,0.5225],[1797343291.662,"buy","YES",5.0,0.43]]},{"id":"7817874","slug":"hype-updown-5m-1797343200","winner":"NO","actual":0.2375,"settled":1797343631.259,"expiry":1797343500,"duration":300,"events":[[1797343340.983,"buy","NO",5.0,0.5025],[1797343397.901,"buy","YES",5.0,0.45]]},{"id":"7817972","slug":"hype-updown-5m-1797344400","winner":"NO","actual":0.2375,"settled":1797344946.247,"expiry":1797344700,"duration":300,"events":[[1797344498.643,"buy","NO",5.0,0.5025],[1797344637.627,"buy","YES",5.0,0.45]]},{"id":"7817986","slug":"sol-updown-5m-1797344700","winner":"NO","actual":0.2375,"settled":1797345009.683,"expiry":1797345000,"duration":300,"events":[[1797344790.719,"buy","YES",5.0,0.5125],[1797344807.551,"buy","NO",5.0,0.44]]},{"id":"7817980","slug":"doge-updown-5m-1797344700","winner":"NO","actual":0.2375,"settled":1797345026.029,"expiry":1797345000,"duration":300,"events":[[1797344725.445,"buy","NO",5.0,0.5025],[1797344741.936,"buy","YES",5.0,0.45]]},{"id":"7818103","slug":"doge-updown-5m-1797345300","winner":"NO","actual":0.2375,"settled":1797345715.69,"expiry":1797345600,"duration":300,"events":[[1797345323.615,"buy","NO",5.0,0.5125],[1797345348.074,"buy","YES",5.0,0.44]]},{"id":"7818108","slug":"bnb-updown-5m-1797345300","winner":"YES","actual":0.2377,"settled":1797345724.066,"expiry":1797345600,"duration":300,"events":[[1797345348.626,"buy","NO",5.0,0.5625],[1797345576.542,"buy","YES",5.0,0.39]]},{"id":"7818156","slug":"bnb-updown-5m-1797345900","winner":"NO","actual":0.2377,"settled":1797346304.377,"expiry":1797346200,"duration":300,"events":[[1797346068.968,"buy","NO",5.0,0.5625],[1797346085.153,"buy","YES",5.0,0.39]]},{"id":"7818130","slug":"xrp-updown-5m-1797345900","winner":"YES","actual":0.4755,"settled":1797346337.196,"expiry":1797346200,"duration":300,"events":[[1797346059.966,"buy","NO",10.0,0.4325],[1797346068.157,"buy","YES",10.0,0.52]]},{"id":"7818140","slug":"eth-updown-15m-1797345900","winner":"YES","actual":-2.1598,"settled":1797346826.243,"expiry":1797346800,"duration":900,"events":[[1797346639.354,"buy","NO",5.0,0.4325]]},{"id":"7818157","slug":"sol-updown-15m-1797345900","winner":"NO","actual":4.975,"settled":1797347030.337,"expiry":1797346800,"duration":900,"events":[[1797346680.283,"buy","NO",10.0,0.5025]]},{"id":"7818212","slug":"hype-updown-15m-1797346800","winner":"NO","actual":0.2375,"settled":1797347709.867,"expiry":1797347700,"duration":900,"events":[[1797346997.349,"buy","NO",5.0,0.5025],[1797347005.78,"buy","YES",5.0,0.45]]},{"id":"7818537","slug":"doge-updown-15m-1797350400","winner":"NO","actual":-2.4625,"settled":1797351486.984,"expiry":1797351300,"duration":900,"events":[[1797350885.026,"buy","YES",5.0,0.4925]]},{"id":"7818535","slug":"xrp-updown-15m-1797350400","winner":"YES","actual":0.475,"settled":1797351609.211,"expiry":1797351300,"duration":900,"events":[[1797351108.337,"buy","NO",10.0,0.5025],[1797351116.778,"buy","YES",10.0,0.45]]},{"id":"7818807","slug":"xrp-updown-5m-1797351900","winner":"NO","actual":-2.5625,"settled":1797352233.592,"expiry":1797352200,"duration":300,"events":[[1797351907.028,"buy","YES",5.0,0.5125]]},{"id":"7818549","slug":"sol-updown-1h-1797350400","winner":"YES","actual":-1.2121,"settled":1797354010.005,"expiry":1797354000,"duration":3600,"events":[[1797352984.726,"buy","NO",5.0,0.5924],[1797352993.5,"sell","NO",5.0,-1.2121]]}]')
EPS=1e-7
OTHER={'YES':'NO','NO':'YES'}

class Inventory:
    def __init__(self):
        self.q={'YES':0.,'NO':0.};self.cost=self.q.copy();self.realized=0.
    def buy(self,s,n,p):self.q[s]+=n;self.cost[s]+=n*p
    def sell(self,s,n,net):
        if n>self.q[s]+1e-5:raise ValueError('Sale exceeds held quantity')
        n=min(n,self.q[s]); basis=self.cost[s]*n/self.q[s] if n>EPS else 0.
        self.q[s]-=n;self.cost[s]-=basis;self.realized+=n*net-basis
    def apply(self,e):
        t,k,s,n,p=e
        if k=='buy':self.buy(s,n,p)
        else:
            # Original logged sale contains total realized P/L rather than net sale price.
            if self.q[s]+EPS<n:raise ValueError('Logged sale exceeds inventory')
            net=self.cost[s]/self.q[s]+p/n;self.sell(s,n,net)
    def exposure(self):
        d=self.q['YES']-self.q['NO'];s='YES' if d>=0 else 'NO'
        return s,abs(d),self.cost[s]/self.q[s] if self.q[s]>EPS else 0.
    def pnl(self,winner):return self.realized+self.q[winner]-sum(self.cost.values())

def validate(m):
    inv=Inventory();full=[]
    for e in m['events']:
        inv.apply(e)
        if inv.exposure()[1]<EPS and min(inv.q.values())>EPS:full.append(e[0])
    return inv.pnl(m['winner']),full,inv.exposure()[1]<EPS and min(inv.q.values())>EPS

def get(url,params=None):
    if params:url+='?'+urlencode(params)
    for i in range(3):
        try:
            with urlopen(Request(url,headers={'User-Agent':'gabagool-readonly-replay/2.0','Accept':'application/json'}),timeout=20) as r:
                return json.load(r)
        except Exception:
            if i==2:raise
            time.sleep(1.5*(i+1))

def arr(x):return json.loads(x) if isinstance(x,str) else x

def fetch_v2(token,start,end):
    points=[];cursor=None;seen=set()
    for _ in range(50):
        params={'token_id':token,'start':start,'end':end,'limit':10000}
        if cursor:params['cursor']=cursor
        r=get('https://data-api.polymarket.com/v2/prices-history',params)
        d=r['data']; items=d if isinstance(d,list) else d.get('points',d.get('history',d.get('items',[])))
        for v in items:
            t=int(v['timestamp']); p=float(v['price']); resolution=int(v['resolution_seconds'])
            if 0<=p<=1 and 0<=resolution<=3600:points.append([t,p,resolution])
        cursor=r.get('next_cursor') or (d.get('next_cursor') if isinstance(d,dict) else None)
        if not cursor:
            if len(items)>=10000:raise ValueError('Possibly truncated history without next cursor')
            break
        if cursor in seen:raise ValueError('Repeated pagination cursor')
        seen.add(cursor)
    else:raise ValueError('Pagination limit exceeded')
    if not points:raise ValueError('Empty v2 price window')
    return points,'v2'

def fetch_clob(token,start,end):
    r=get('https://clob.polymarket.com/prices-history',{'market':token,'startTs':start,'endTs':end,'fidelity':1})
    points=[[int(v['t']),float(v['p']),60] for v in r['history'] if 0<=float(v['p'])<=1]
    if not points:raise ValueError('Empty CLOB price window')
    return points,'clob_1m_conservative'

def fetch_market(m,a):
    slug=m['slug']; start=math.floor(m['events'][0][0])-max(180,a.max_age+60);end=m['expiry']
    path=Path(a.cache)/(slug+'.json')
    if path.exists() and not a.refresh:
        try:
            r=json.loads(path.read_text());
            if r['start']<=start and r['end']>=end and all(r['sides'][s]['points'] for s in OTHER):return r
        except Exception:pass
    r={'slug':slug,'start':start,'end':end,'sides':{},'errors':[]}
    try:
        meta=get('https://gamma-api.polymarket.com/markets/slug/'+quote(slug))
        if meta.get('slug')!=slug:raise ValueError('Slug mismatch')
        outcomes=arr(meta['outcomes']);ids=arr(meta['clobTokenIds'])
        if len(outcomes)!=2 or len(ids)!=2:raise ValueError('Not a binary market')
        mapping={}
        for o,token in zip(outcomes,ids):
            s={'yes':'YES','up':'YES','no':'NO','down':'NO'}.get(o.lower().strip())
            if s:mapping[s]=str(token)
        if set(mapping)!=set(OTHER):raise ValueError('Ambiguous outcome mapping')
        for s,token in mapping.items():
            try:
                points,source=fetch_v2(token,start,end)
            except Exception as exc:
                r['errors'].append(s+' v2: '+str(exc))
                if a.no_clob_fallback:continue
                try:points,source=fetch_clob(token,start,end)
                except Exception as exc:r['errors'].append(s+' CLOB: '+str(exc));continue
            r['sides'][s]={'source':source,'points':sorted(points),'token_id':token}
        if all(s in r['sides'] for s in OTHER):
            tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(r,separators=(',',':')));tmp.replace(path)
    except Exception as exc:r['errors'].append(str(exc))
    return r

class Quotes:
    def __init__(self,market,max_age,max_resolution,expiry):
        self.series={};self.max_age=max_age
        for s,v in market.get('sides',{}).items():
            # Conservative bucket rule: a price cannot be known until bucket end.
            # Do not use any resolution/settlement observation becoming available at expiry.
            pts=sorted((t+r,t,p,r) for t,p,r in v['points'] if 0<=r<=max_resolution and t+r<expiry)
            self.series[s]=([p[0] for p in pts],pts)
    def at(self,s,t):
        if s not in self.series:return None
        times,pts=self.series[s];i=bisect.bisect_right(times,t)-1
        if i<0:return None
        available,ts,p,res=pts[i]
        if t-ts>self.max_age:return None
        return p,ts,res

def rule(name,**kw):return dict(name=name,**kw)

def strategies():
    out=[rule('original')]
    for t in (15,30,45,60,90,120,150,180):out.append(rule('sell_%ds'%t,timeout=t,exit='sell'))
    for t in (30,60,90,120,180):out.append(rule('best_exit_%ds'%t,timeout=t,exit='best'))
    for loss in (.05,.10,.15,.20):
        for method in ('sell','best'):out.append(rule('%s_stop_%dc'%(method,round(loss*100)),stop=loss,exit=method))
    out.extend([rule('adaptive_only',adaptive=True),rule('adaptive_best_stop10',adaptive=True,stop=.10,exit='best'),
                rule('adaptive_best_stop15',adaptive=True,stop=.15,exit='best'),
                rule('adaptive_best_90s',adaptive=True,timeout=90,exit='best'),
                rule('adaptive_best_120s',adaptive=True,timeout=120,exit='best'),
                rule('duration_best',duration=True,timeout=True,exit='best'),
                rule('duration_adaptive_stop10',duration=True,adaptive=True,timeout=True,stop=.10,exit='best'),
                rule('duration_adaptive_stop15',duration=True,adaptive=True,timeout=True,stop=.15,exit='best'),
                rule('duration_adaptive_no_stop',duration=True,adaptive=True,timeout=True,exit='best')])
    return out

def cap(age,duration,dynamic):
    if not dynamic:stages=[(0,.95),(15,.97),(30,.99),(60,1.),(90,1.03),(120,1.05)]
    else:
        soft,zero={300:(10,30),900:(20,60),3600:(30,90)}[duration]
        stages=[(0,.95),(soft,.97),((soft+zero)/2,.99),(zero,1.),(zero+15,1.03),(zero+30,1.05)]
    return max(v for t,v in stages if age>=t)

def replay(m,quotes,r,a):
    inv=Inventory();events=m['events'];idx=0;expiry=m['expiry'];start=events[0][0];clock=None;lastside=None
    actual_calc,full_times,actual_full=validate(m)
    result=dict(strategy=r['name'],id=m['id'],slug=m['slug'],duration=m['duration'],original_pnl=m['actual'],baseline_rebuilt=actual_calc,
                pnl=m['actual'],delta=0.,action='none',reason='',action_utc='',age_seconds='',shares=0.,entry_cost='',price_proxy='',net_execution_price='',
                other_proxy='',quote_age='',quote_resolution='',missed_actual_full_hedge=0,actual_full_hedge_replaced=0,
                suppressed_events=0,checks=0,missing_checks=0,unhedged_share_seconds=0.,unhedged_dollar_seconds=0.,max_unhedged_cost=0.)
    # Replay union of exact logged events and a decision grid. The clock starts on
    # actual fill; it resets on full hedge or direction flip, not on same-side additions.
    ticks=[start+i*a.step for i in range(1,math.ceil((expiry-start)/a.step)) if start+i*a.step<expiry]
    timeline=sorted(set(ticks+[e[0] for e in events if e[0]<expiry]));last=start;stopped=False
    def update_clock(t):
        nonlocal clock,lastside
        s,q,c=inv.exposure()
        if q<EPS:clock=None;lastside=None
        elif clock is None or s!=lastside:clock=t;lastside=s
    for t in timeline:
        s,q,c=inv.exposure();result['unhedged_share_seconds']+=q*(t-last);result['unhedged_dollar_seconds']+=q*c*(t-last);last=t
        while idx<len(events) and events[idx][0]<=t:
            e=events[idx];inv.apply(e);update_clock(e[0]);idx+=1
        s,q,c=inv.exposure();result['max_unhedged_cost']=max(result['max_unhedged_cost'],q*c)
        if q<EPS or clock is None or t-clock< a.min_delay:continue
        age=t-clock;opp=OTHER[s];deadline=r.get('timeout')
        if r.get('duration') and deadline:deadline={300:60,900:120,3600:180}[m['duration']]
        # Risk deadline is relative to exposure, with near-expiry guard only in duration rules.
        due=bool(deadline and age>=deadline) or bool(r.get('duration') and expiry-t<=15)
        if not (due or r.get('adaptive') or r.get('stop')):continue
        result['checks']+=1
        first=quotes.at(s,t);second=quotes.at(opp,t)
        # Never backdate a decision using data observed before the current exposure episode.
        if first and first[1]+first[2]<clock:first=None
        if second and second[1]+second[2]<clock:second=None
        bid=max(0.,first[0]-a.haircut) if first else None
        ask=min(1.,second[0]+a.haircut) if second else None
        # 0 bids are non-executable; ask 1 is also not a valid new trade.
        sell_value=bid if bid is not None and bid>0 else None
        hedge_value=1-ask if ask is not None and ask<1 else None
        needs_both=r.get('exit')=='best';needs_first=bool(r.get('stop')) or (due and not needs_both);needs_second=bool(r.get('adaptive')) or needs_both
        if (needs_first and first is None) or (needs_second and second is None) or (needs_both and first is None):result['missing_checks']+=1
        action=None;reason=''
        # Relaxed hedge first: includes logged average cost and estimated acquisition friction.
        if r.get('adaptive') and hedge_value is not None and c+ask<=cap(age,m['duration'],r.get('duration'))+EPS:
            action='hedge';reason='adaptive_pair_cost'
        else:
            # Trigger on first-leg mark loss. A best-exit rule then compares net alternatives.
            stop=bool(r.get('stop') and bid is not None and c-bid>=r['stop']-EPS)
            if due or stop:
                reason='stop_loss' if stop else 'timeout'
                if r.get('exit')=='best':
                    # No best-route comparison if either price missing.
                    if first is not None and second is not None:
                        if hedge_value is not None and (sell_value is None or hedge_value>sell_value):action='hedge'
                        elif sell_value is not None:action='sell'
                elif sell_value is not None:action='sell'
        if not action:continue
        chosen=first if action=='sell' else second
        px=bid if action=='sell' else ask
        result.update(action=action,reason=reason,action_utc=dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat(),age_seconds=round(age,3),shares=q,entry_cost=c,
                      price_proxy=chosen[0],net_execution_price=px,other_proxy=(second if action=='sell' else first)[0] if (second if action=='sell' else first) else '',
                      quote_age=round(t-chosen[1],3),quote_resolution=chosen[2],suppressed_events=len(events)-idx)
        if action=='sell':inv.sell(s,q,px)
        else:inv.buy(opp,q,px)
        # Freeze market after intervention. We cannot assume later orders generated
        # under a different inventory state would still occur. Preserve existing pairs.
        later_full=any(x>t for x in full_times)
        result['missed_actual_full_hedge']=int(action=='sell' and later_full)
        result['actual_full_hedge_replaced']=int(action=='hedge' and later_full)
        stopped=True;break
    if not stopped:
        s,q,c=inv.exposure();result['unhedged_share_seconds']+=q*max(0,expiry-last);result['unhedged_dollar_seconds']+=q*c*max(0,expiry-last)
        # All original actions retained; use logged exact realized profit.
    else:
        # Original fill prices are rounded in the log; small reconstruction error
        # is reported, not silently added to counterfactual results.
        result['pnl']=inv.pnl(m['winner']);result['delta']=result['pnl']-m['actual']
    return result

def write_csv(path,rows):
    with open(path,'w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)

def summarise(name,rows,baseline):
    n=len(rows);p=sum(r['pnl'] for r in rows);checks=sum(r['checks'] for r in rows);missing=sum(r['missing_checks'] for r in rows)
    complete=[r for r in rows if r['missing_checks']==0];cbase=sum(r['original_pnl'] for r in complete);cp=sum(r['pnl'] for r in complete)
    return dict(strategy=name,markets=n,estimated_pnl=round(p,4),delta=round(p-baseline,4),wins=sum(r['pnl']>EPS for r in rows),losses=sum(r['pnl']<-EPS for r in rows),
        breakeven=sum(abs(r['pnl'])<=EPS for r in rows),sales=sum(r['action']=='sell' for r in rows),synthetic_hedges=sum(r['action']=='hedge' for r in rows),
        missed_actual_full_hedges=sum(r['missed_actual_full_hedge'] for r in rows),actual_full_hedges_replaced=sum(r['actual_full_hedge_replaced'] for r in rows),
        suppressed_logged_events=sum(r['suppressed_events'] for r in rows),decision_checks=checks,missing_checks=missing,coverage_pct=round(100*(checks-missing)/checks,2) if checks else '',
        fully_observed_markets=len(complete),observed_subset_baseline=round(cbase,4),observed_subset_pnl=round(cp,4),observed_subset_delta=round(cp-cbase,4),
        unhedged_share_seconds=round(sum(r['unhedged_share_seconds'] for r in rows),2),
        unhedged_dollar_seconds=round(sum(r['unhedged_dollar_seconds'] for r in rows),2),
        pnl_per_1000_unhedged_dollar_seconds=round(1000*p/sum(r['unhedged_dollar_seconds'] for r in rows),6) if sum(r['unhedged_dollar_seconds'] for r in rows)>EPS else '')

def self_test():
    class A:step=5;min_delay=1;haircut=.02
    a=A();m=dict(id='test',slug='test',duration=300,expiry=300,winner='NO',actual=.25,events=[[0,'buy','YES',5,.5],[120,'buy','NO',5,.45]])
    q=Quotes({'sides':{'YES':{'points':[[5,.40,0],[90,.35,0]]},'NO':{'points':[[5,.60,0],[90,.63,0]]}}},300,60,300)
    assert abs(validate(m)[0]-.25)<EPS
    r=replay(m,q,rule('sell_90',timeout=90,exit='sell'),a)
    assert r['action']=='sell' and abs(r['pnl']+.85)<EPS and r['missed_actual_full_hedge']==1
    r=replay(m,q,rule('best_90',timeout=90,exit='best'),a)
    assert r['action']=='hedge' and abs(r['pnl']+.75)<EPS
    # A future-containing minute bucket must not be used earlier.
    q2=Quotes({'sides':{'YES':{'points':[[10,.9,60]]}}},120,60,300)
    assert q2.at('YES',69) is None and q2.at('YES',70)[0]==.9
    # A missing price or zero bid does not become an imaginary execution.
    q3=Quotes({'sides':{'YES':{'points':[[90,.01,0]]}}},300,60,300)
    assert replay(m,q3,rule('sell_90',timeout=90,exit='sell'),a)['action']=='none'
    # Actual partial hedge followed by sell: retain matched inventory.
    m2=dict(m,actual=0.,events=[[0,'buy','YES',5,.5],[10,'buy','NO',2,.45]])
    r=replay(m2,q,rule('sell_90',timeout=90,exit='sell'),a)
    assert r['shares']==3 and abs(r['pnl']-(2-.9-2.5+3*.33))<EPS
    print('Synthetic replay tests passed.')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--log',help='Optional Gabagool log to reconstruct instead of embedded data')
    p.add_argument('--date',default='2026-12-15',help='Settlement day in Europe/Vienna when using --log')
    p.add_argument('--haircut',type=float,default=.02,help='Per-share adverse execution adjustment, on both buy and sell proxies')
    p.add_argument('--step',type=int,default=5,help='Decision grid seconds; not price data resolution')
    p.add_argument('--max-age',type=int,default=90,help='Maximum seconds since price observation timestamp')
    p.add_argument('--max-resolution',type=int,default=60,help='Reject coarser price buckets')
    p.add_argument('--min-delay',type=int,default=5,help='Minimum seconds after exposure begins before synthetic execution')
    p.add_argument('--workers',type=int,default=6);p.add_argument('--cache',default='gabagool_price_cache');p.add_argument('--output-dir',default='gabagool_replay_results')
    p.add_argument('--refresh',action='store_true');p.add_argument('--no-clob-fallback',action='store_true');p.add_argument('--self-test',action='store_true')
    p.add_argument('--offline',action='store_true',help='Only use cached prices; no network calls')
    a=p.parse_args()
    if a.self_test:self_test();return
    if not 0<=a.haircut<1 or a.step<1 or a.max_age<0 or a.max_resolution<0 or a.min_delay<0 or not 1<=a.workers<=12:p.error('Invalid numeric parameter')
    markets=parse(a.log,a.date) if a.log else EMBEDDED
    if not markets:raise SystemExit('No settled positions.')
    baseline=sum(m['actual'] for m in markets);rebuilt=[validate(m)[0]-m['actual'] for m in markets]
    if max(map(abs,rebuilt))>.02:raise SystemExit('Baseline mismatch >2 cents on at least one position; refusing replay. Inspect log parser.')
    print(f'Baseline: {len(markets)} markets, {sum(len(m["events"]) for m in markets)} events, P/L ${baseline:.4f}; max reconstruction error ${max(map(abs,rebuilt)):.4f}',flush=True)
    Path(a.cache).mkdir(parents=True,exist_ok=True);out=Path(a.output_dir);out.mkdir(parents=True,exist_ok=True)
    histories={};diagnostics=[]
    def job(m):
        if a.offline:
            path=Path(a.cache)/(m['slug']+'.json')
            try:return json.loads(path.read_text())
            except Exception:return {'slug':m['slug'],'sides':{},'errors':['No cache']}
        return fetch_market(m,a)
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        for i,(m,h) in enumerate(zip(markets,pool.map(job,markets)),1):
            histories[m['id']]=h
            row={'slug':m['slug'],'id':m['id'],'YES_points':len(h['sides'].get('YES',{}).get('points',[])),'NO_points':len(h['sides'].get('NO',{}).get('points',[])),
                'YES_source':h['sides'].get('YES',{}).get('source',''),'NO_source':h['sides'].get('NO',{}).get('source',''),'errors':' | '.join(h.get('errors',[]))}
            diagnostics.append(row);print(f'[{i}/{len(markets)}] {m["slug"]}: YES {row["YES_points"]}, NO {row["NO_points"]}',flush=True)
    write_csv(out/'price_coverage.csv',diagnostics)
    if not any(d['YES_points'] or d['NO_points'] for d in diagnostics):raise SystemExit('No historical prices retrieved. See price_coverage.csv; no counterfactual results produced.')
    quotes={m['id']:Quotes(histories[m['id']],a.max_age,a.max_resolution,m['expiry']) for m in markets}
    allrows=[];summary=[]
    for r in strategies():
        rows=[replay(m,quotes[m['id']],r,a) for m in markets];allrows.extend(rows);summary.append(summarise(r['name'],rows,baseline))
    # common cohort: only markets with no missing decision checks in ALL variants.
    bad={r['id'] for r in allrows if r['missing_checks']}; common={m['id'] for m in markets}-bad
    for s in summary:
        rows=[r for r in allrows if r['strategy']==s['strategy'] and r['id'] in common];s['common_cohort_markets']=len(rows);s['common_cohort_delta']=round(sum(r['delta'] for r in rows),4)
    summary.sort(key=lambda s:s['estimated_pnl'],reverse=True)
    write_csv(out/'strategy_summary.csv',summary);write_csv(out/'position_results.csv',allrows)
    breakdown=[]
    for r in strategies():
        group=[x for x in allrows if x['strategy']==r['name']]
        for dim,fn in [('asset',lambda x:x['slug'].split('-')[0]),('duration_seconds',lambda x:x['duration'])]:
            for key in sorted({fn(x) for x in group}):
                rows=[x for x in group if fn(x)==key]
                breakdown.append(dict(dimension=dim,group=key,**summarise(r['name'],rows,sum(x['original_pnl'] for x in rows))))
    write_csv(out/'strategy_breakdown.csv',breakdown)
    (out/'run_config.json').write_text(json.dumps(vars(a),indent=2))
    print('\nESTIMATED SCENARIOS (missing checks retain original actions until prices become available):')
    print(f'{"Strategy":30s} {"P/L":>9s} {"Delta":>9s} {"Sell":>5s} {"Hedge":>5s} {"Missed":>6s} {"Cover%":>7s}')
    for s in summary:
        print(f'{s["strategy"]:30s} {s["estimated_pnl"]:9.2f} {s["delta"]:9.2f} {s["sales"]:5d} {s["synthetic_hedges"]:5d} {s["missed_actual_full_hedges"]:6d} {str(s["coverage_pct"]):>7s}')
    print(f'\nCommon fully observed cohort: {len(common)}/{len(markets)} markets. Compare common_cohort_delta in summary.')
    print('Prices are historical proxies, not executable bid/ask or depth. No live orders; no wallet credentials.')
    print('Files:',out/'strategy_summary.csv',out/'position_results.csv',out/'price_coverage.csv')

def parse(path,day):
    local=dt.datetime.fromisoformat(day).replace(tzinfo=ZoneInfo('Europe/Vienna'));start=local.timestamp();end=(local+dt.timedelta(days=1)).timestamp()
    positions=collections.defaultdict(list); settled={}; names={}; pending=None; last_res=None
    def ts(s):return dt.datetime.strptime(s[:23],'%Y-%m-%d %H:%M:%S,%f').replace(tzinfo=dt.timezone.utc).timestamp()
    for line in open(path,errors='replace'):
        if ' - ' not in line:continue
        m=re.search(r'position added: (\d+) \| ([\d.]+) shares @ \$([\d.]+)',line)
        if m:
            side=re.search(r'\b(YES|NO) position added:',line)[1]; id=m[1]; positions[id].append([ts(line),'buy',side,float(m[2]),float(m[3])]);continue
        m=re.search(r'Accumulate (?:sell|stop) (YES|NO) ([\d.]+) @ \$[\d.]+.*\| (\S+)',line)
        if m:pending=(ts(line),m[1],m[3]);continue
        m=re.search(r'Sold ([\d.]+) (YES|NO), realized \$(-?[\d.]+)',line)
        if m and pending and pending[1]==m[2] and ts(line)-pending[0]<10:
            positions['slug:'+pending[2]].append([ts(line),'sell',m[2],float(m[1]),float(m[3])]);pending=None;continue
        m=re.search(r'Position resolved: (\d+) \| Profit: \$(-?[\d.]+)',line)
        if m:last_res=(ts(line),m[1],float(m[2]));continue
        m=re.search(r'Closed (\S+) \| (YES|NO) won \| profit',line)
        if m and last_res and ts(line)-last_res[0]<2:
            t,id,p=last_res;last_res=None
            if start<=t<end:settled[id]=(t,p,m[1],m[2])
    out=[]
    for id,(t,p,slug,winner) in settled.items():
        events=sorted(positions[id]+positions['slug:'+slug]); events=[e for e in events if e[0]<=t]
        if not events:raise ValueError('Missing events '+id)
        m=re.fullmatch(r'\w+-updown-(5m|15m|1h)-(\d+)',slug)
        if not m:raise ValueError('Unknown market '+slug)
        duration={'5m':300,'15m':900,'1h':3600}[m[1]]; expiry=int(m[2])+duration
        out.append(dict(id=id,slug=slug,winner=winner,actual=p,settled=t,expiry=expiry,duration=duration,events=events))
    return out

if __name__=="__main__":main()
