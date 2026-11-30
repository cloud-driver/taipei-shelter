import csv,re,collections,json,pathlib
def read(p,enc): 
 with open(p,encoding=enc,newline='') as f: return list(csv.DictReader(f))
records=read('ages.full','cp950')
a=[x for x in records if (x['年份'],x['月份'])==('115','10')]
d=[x for x in read('districts.csv','cp950') if (x['年份'],x['月份'])==('115','10')]
g=read('geometry.csv','utf-8')
print('records',len(records), 'target',len(a), 'districts',len(d),'geometry',len(g))
for typ in {len(r['區域代碼']) for r in a}: 
 group=[r for r in a if len(r['區域代碼'])==typ]; print('code length',typ,'counts',dict(collections.Counter(r['性別'] for r in group)), 'sample',[(r['區域代碼'],r['區域別']) for r in group[:9]])
agecols=[k for k in records[0] if re.fullmatch(r'\d+歲數量',k) or k=='100歲以上']
assert len(agecols)==101
assert len(d)==13
district_by_prefix={r['區域代碼']:r['區域別'].strip() for r in a if len(r['區域代碼'])==8 and r['性別']=='計' and r['區域別'].strip()!='總計'}
pop=[r for r in a if len(r['區域代碼'])==11 and r['性別']=='計']
geom_by_name={(r['SECT_NAME'].strip(),r['LIE_NAME'].strip()):r for r in g}
geom_by_code={r['CPTVID'].strip():r for r in g}
assert len(geom_by_name)==len(geom_by_code)==len(g)
pop_keys={}; transformed_keys={}; totals=collections.Counter(); counts=collections.Counter(); issues=collections.defaultdict(list); out=[]
for r in pop:
 c=r['區域代碼']; dist=district_by_prefix[c[:8]]; name=r['區域別'].strip()
 k=(dist,name); assert k not in pop_keys; pop_keys[k]=c
 tc=c[:3]+c[5:7]+"00"+c[8:]; assert tc not in transformed_keys; transformed_keys[tc]=k
 vals=[int(r[col]) for col in agecols]; total=int(r['總計']); p65=sum(vals[65:])
 if sum(vals)!=total: issues['age_sum'].append([c,total,sum(vals)])
 totals[dist]+=total; counts[dist]+=1
 m=geom_by_name.get(k); m_code=geom_by_code.get(tc)
 if m is None: issues['no_name_match'].append([c,k,tc,m_code and m_code['LIE_NAME']])
 if m_code is None: issues['no_code_match'].append([c,k,tc,m and m['CPTVID']])
 if m is not m_code: issues['different_matches'].append([c,k,tc,m,m_code])
 approved_name = ('糖廍里' if (c, dist, name, tc, m_code and m_code['LIE_NAME']) ==
  ('63000070015', '萬華區', '糖?里', '6300700015', '糖蔀里') else None)
 if m_code and (m is m_code or approved_name):
  out.append(dict(stat_month='2026-10',population_code=c,boundary_code=tc,district=dist,village=approved_name or name,population_source_name=name,boundary_source_name=m_code['LIE_NAME'],registered_population=total,population_65_plus=p65,share_65_plus=round(p65/total,8) if total else None,area_km2=round(float(m_code['area_m2'])/1e6,8),people_per_km2=round(total/(float(m_code['area_m2'])/1e6),4)))
print('unmatched geom names', sorted(set(geom_by_name)-set(pop_keys)))
print('unmatched geom codes', sorted(set(geom_by_code)-set(transformed_keys)))
print('geometry checks',dict(collections.Counter(x['valid'] for x in g)), min(float(x['area_m2']) for x in g))
print('issues',json.dumps(issues,ensure_ascii=False))
qa=[]
for r in d:
 n=r['行政區'].strip(); target=int(r['人口數_合計數量']); target_c=int(r['里數_戶籍登記']); got=totals[n] if n!='總計' else sum(totals.values()); gotc=counts[n] if n!='總計' else sum(counts.values());print(n,got,target,got-target,gotc,target_c); qa.append(dict(district=n,joined_population=got,official_population=target,population_difference=got-target,joined_villages=gotc,official_villages=target_c))
print('population_65_plus',sum(x['population_65_plus'] for x in out),'rows',len(out))
assert set(geom_by_code) == set(transformed_keys)
assert len(pop) == len(g) == len(out) == 456
assert not issues['age_sum'] and not issues['no_code_match']
assert all(x['valid']=='1' and float(x['area_m2'])>0 for x in g)
assert all(q['population_difference']==0 and q['joined_villages']==q['official_villages'] for q in qa)
city=next(q for q in qa if q['district']=='總計'); assert sum(x['registered_population'] for x in out)==city['official_population']
print('senior share',sum(x['population_65_plus'] for x in out)/city['official_population'])
with open('anxing_2026-10_qa.json','w',encoding='utf-8') as f:
 json.dump(dict(stat_month='2026-10',joined_rows=len(out),district_checks=qa,name_discrepancies=issues['no_name_match'],geometry_crs='EPSG:3826',valid_geometries=len(g)),f,ensure_ascii=False,indent=2)
if out:
 with open('anxing_2026-10_villages.csv','w',encoding='utf-8-sig',newline='') as f:
  w=csv.DictWriter(f,fieldnames=out[0].keys()); w.writeheader(); w.writerows(sorted(out,key=lambda x:x['boundary_code']))

if pathlib.Path('geometry_wgs84.geojson').is_file():
 bycode={x['boundary_code']:x for x in out}
 with open('geometry_wgs84.geojson',encoding='utf-8') as f: geo=json.load(f)
 for feature in geo['features']:
  feature['properties']=bycode.pop(str(feature['properties']['CPTVID']))
 assert not bycode and len(geo['features'])==456 and all(x['geometry'] for x in geo['features'])
 with open('anxing_2026-10_villages.geojson','w',encoding='utf-8') as f:
  json.dump(geo,f,ensure_ascii=False,separators=(',',':'))
