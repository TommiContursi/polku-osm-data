"""The live release's HTTP and actual browser-consumer health; with --release-dir, that it is the one just promoted.

Polku's weekly job runs this from its own checkout (`python <this repository>/tools/osm_data/health.py`), since the
browser check is Polku's `tools/osm_data/measure_browser.py`, read from the working directory. That job holds no
publishing credentials: a failure after promotion is rolled back by a job of its own (`publish.py rollback`)."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.osm_data import publish as p


def verify(output,release_dir=None):
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    expected=p.validate(json.loads((Path(release_dir)/'manifest.json').read_bytes())) if release_dir else None
    url=p.public_url(os.environ['OSM_PUBLIC_URL'])+'/current.json'
    if expected:
        live=p.validate(json.loads(p.get(url)),pointed=True)
        p.require(live==p.current(expected),'Live release differs from the just-published candidate')
    else:
        live=p.check(url)
    p.require(os.environ.get('POLKU_URL'),"POLKU_URL names no app: a server of Polku's checkout (polkumap.com publishes no modules)")
    with (output/'browser.json').open('w') as stdout,(output/'browser.log').open('w') as stderr:
        subprocess.run([sys.executable,'tools/osm_data/measure_browser.py','--country','all'],
                       stdout=stdout,stderr=stderr,check=True,timeout=480)  # (a run took 168 s, the next over 180)
    result=json.loads((output/'browser.json').read_text())
    urls=set()
    for cases in result['cases'].values():
        for row in cases:
            for product in [row,row['lighting'],*row['details'].values()]:
                urls.update(n['url'] for n in product['network'])
    base=url.removesuffix('/current.json')
    # each dataset's URLs: its archive, or the cells its index names and the index's pages, since a page alone answers for
    # a tile its cells don't hold (Polku #1932)
    reads={}
    for name,dataset in live['datasets'].items():
        if name=='routes':continue  # (Polku reads them only when its list of marked routes is opened: Polku #2540)
        reads[name]={base+'/'+dataset['url']}
        if dataset.get('format')==p.CELLS:
            body=p.get(base+'/'+dataset['url'],immutable=True)
            reads[name]={base+'/'+p.shared_path(c) for c in [*p.cells_of(body,p.index_entry(dataset)),*p.page_entries(dataset)]}
    extended = 'geometry' in live['datasets']
    # four countries' products: seven in a release from before reedbeds (Polku #1144), eight from before the points (Polku
    # #1179), nine from before the river barriers (Polku #1617), ten from before the districts' names (Polku #1358), eleven
    # from before the eateries (Polku #121), twelve from before the traffic lights (Polku #3626), which a rollback can restore; and Finland's NLS surface estimates when the build
    # had a sidecar (Polku #1799); and the trail tiles, the lit ways', the uphill grades' and the land's details', an archive
    # a zoom over the four (Polku #1828, #2134)
    expected_count = (4 * (7 + sum(k in live['datasets'] for k in ('wetlands', 'points', 'barriers', 'districts', 'eateries', 'signals'))) +
                      extended + ('nls' in live['datasets']) + sum(d.get('kind') in {'trailtiles','littiles','uptiles','landtiles'} for d in live['datasets'].values()))
    p.require(len(reads)==expected_count and all(urls & r for r in reads.values()) and {u for u in urls if '.pmtiles' in u}<=set().union(*reads.values()),
              'Browser consumers did not verify all current release archives')
    if extended:
        p.require(all(len(result.get('geometry_checks',{}).get(profile,[]))==6 and
                      all(r.get('complete') is True and r.get('consumers_verified') is True for r in result['geometry_checks'][profile])
                      for profile in ('desktop','phone_emulated')),
                  'Live geometry area checks are incomplete')
    receipt={'release':live['release'],'checked_at':datetime.now(timezone.utc).isoformat(),'archive_count':expected_count,'browser_cases':sum(map(len,result['cases'].values()))}
    p.require(receipt['browser_cases']==32,'Live consumer cases are incomplete')
    (output/'health.json').write_text(json.dumps(receipt,sort_keys=True)+'\n')
    print(json.dumps(receipt,sort_keys=True))
    return receipt


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--release-dir',type=Path)
    args=parser.parse_args();verify(args.output,args.release_dir)


if __name__=='__main__': main()
