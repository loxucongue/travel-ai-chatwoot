"""Pinned, reproducible overlays for the live 1.0 worker only."""
import hashlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHANGES = {'reception_v3/service.py':'service.new', 'reception_v3/skills.py':'skills.new',
           'reception_v3/consultation.py':'consultation.new',
           'reception_v3/skills/tibet-ali-15d/SKILL.md':'ali-guide.md'}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(active, output=HERE):
    import knowledge, campaign, intro
    src = active/'reception_v3'
    service = (src/'service.py').read_text(encoding='utf8')
    assert sha(src/'service.py')=='de47b3019a04abf7968e4ff6fc9b2036ead82c4a7b72513e9392aec6dd00c431'
    assert sha(src/'skills.py')=='b846829e03ee8b96c73fedc7a837d2a7fc4b88f931f825bd6ebeb93b3444f92c'
    assert sha(src/'consultation.py')=='8e5c90e1e8376ba0727561d9562fc62a5216dd469c36fdaac80a141936614b71'
    guide_path = src/'skills/tibet-ali-15d/SKILL.md'
    assert sha(guide_path)=='b1d75557157247504bd24886a1fbbe073eda2264a8f174a0a75f0a8ea708614a'
    service = intro.patch(service)
    skills = knowledge.patch_skills((src/'skills.py').read_text(encoding='utf8'))
    consultation = knowledge.patch_consultation((src/'consultation.py').read_text(encoding='utf8'))
    guide = knowledge.guide(guide_path.read_text(encoding='utf8'))
    anchor='半天後本輪發第一張轉山跟進圖'
    assert guide.count(anchor)==1
    guide=guide.replace(anchor,'半天後評估第一篇精華轉山圖文，合適時只選一個 material_rule_id=tibet_ali_15d_followup_kora，'
                        '不自行填圖或加寫其它內容，由系統按順序送出。已發過或當下不適合就跳過。發出後')
    service=campaign.patch_service(service)
    skills=campaign.patch_skills(skills)
    sources = [service,skills,consultation,guide]
    for (key, name), source in zip(CHANGES.items(),sources,strict=True):
        if key.endswith('.py'):
            compile(source, key, 'exec')
        (output/name).write_bytes(source.encode('utf8'))
    return {k:sha(output/v) for k,v in CHANGES.items()}


if __name__=='__main__':
    # Local build always uses an explicit staging directory.
    import sys, shutil, json
    current, candidate = [Path(p).resolve() for p in sys.argv[1:]]
    assert current != candidate and candidate.name=='candidate-1222'
    digest=build(current/'backend/app',candidate)
    for k,name in CHANGES.items():
        shutil.copyfile(candidate/name, candidate/'backend/app'/k)
    print(json.dumps(digest,sort_keys=True))
