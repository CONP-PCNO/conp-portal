"""Command Line Interface Module

Module that contains the special command line tools

"""
import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta

import click

from app import db
from app.models import Dataset as DBDataset
from app.models import Experiment as DBExperiment
from app.threads import UpdatePipelineData


def register(app):

    @app.cli.command('print_env')
    def print_env():
        """
        Prints the flask environment variables for debugging purposes.
        """
        for key, value in os.environ.items():
            print(f"{key}: {value}")

    @app.cli.command('print_config')
    def print_config():
        """
        Prints the flask config environment for debugging purposes.
        """
        for key, value in app.config.items():
            print(f"{key}: {value}")

    @app.cli.command('seed_aff_types_db')
    def seed_aff_types_db():
        """
        Wrapper to call seeding the affiliation types
        """
        _seed_aff_types_db(app)

    @app.cli.command('seed_admin_acct_db')
    def seed_admin_acct_db():
        """
        Wrapper to call seeding the administration account
        """
        _seed_admin_acct_db(app)

    @app.cli.command("seed_test_datasets_db")
    def seed_test_datasets_db():
        """
        Wrapper to call the seeding of static test datasets
        """
        _seed_test_datasets_db(app)

    @app.cli.command("seed_test_db")
    def seed_test_db():
        """
        Wrapper to call the seeding of the test database. This will seed the affiliation types, admin account, and test datasets.
        """
        _seed_aff_types_db(app)
        _seed_admin_acct_db(app)
        _seed_test_datasets_db(app)

    @app.cli.command("seed_test_experiments")
    def seed_test_experiments():
        """
        Wrapper to update experiments from the conp-experiments repository
        """
        _update_experiments(app)

    @app.cli.command('update_experiments')
    def update_experiments():
        """
        Refresh the conp-experiments checkout and the Experiment rows
        (same as seed_test_experiments, which is kept for old scripts)
        """
        click.echo("Refreshing experiment metadata from conp-experiments...")
        _update_experiments(app)
        click.echo("Experiment metadata update complete.")

    @app.cli.command('update_pipeline_data')
    def update_pipeline_data():
        """
        Wrapper to call the updating to the pipeline data
        """
        click.echo("Refreshing available pipelines from Zenodo...")
        _update_pipeline_data(app)
        click.echo("Pipeline data update complete.")

    @app.cli.command('update_datasets')
    def update_datasets():
        """
        Wrapper to call the updating to the datasets metadata
        and search index
        """
        click.echo("Refreshing dataset metadata from conp-datasets...")
        _update_datasets(app)
        click.echo("Rebuilding the dataset search index...")
        _update_index(app, DBDataset, True)
        _report_stale_datasets(app)
        click.echo("Dataset metadata and search index update complete.")

    @app.cli.command('prune_datasets')
    @click.option('--apply', 'apply_changes', is_flag=True, default=False,
                  help='Remove the rows listed (without it, only list them).')
    @click.option('--reason', default=None,
                  help='Why they were removed, shown on their ARK page.')
    @click.option('--replaced-by', 'replaced_by', default=None,
                  help='dataset_id of the dataset that replaces them, linked from their page.')
    @click.option('--force', is_flag=True, default=False,
                  help='Allow removing more than a quarter of the datasets.')
    def prune_datasets(apply_changes, reason, replaced_by, force):
        """
        List (or, with --apply, remove) datasets the Portal still has but
        conp-dataset no longer lists. Their ARKs are kept: each becomes a
        "retired" record that its ARK and old address show (HTTP 410).
        """
        _prune_datasets(app, apply_changes=apply_changes, reason=reason, replaced_by=replaced_by, force=force)
        click.echo("Dataset metadata and search index update complete.")

    @app.cli.command('update_index')
    @click.option(
        '--schema',
        '-s',
        is_flag=True,
        show_default=True,
        default=False,
        help='Kept for compatibility: the index is now always rebuilt from scratch',
    )
    def update_index(schema):
        """
        Rebuild the search index from the datasets table (always from
        scratch, so running it more than once never duplicates datasets)
        """
        _update_index(app, DBDataset, schema)

    @app.cli.command('update_analytics')
    @click.option('--refetch-since', 'refetch_since', default=None, metavar='YYYY-MM-DD',
                  help='Back up the analytics tables, delete the Matomo rows from this day on, and fetch '
                       'them again (for example after changing MATOMO_SEGMENT).')
    def update_analytics(refetch_since):
        """
        Wrapper to call the update of the analytics tables
        """
        if refetch_since:
            print(_refetch_matomo_since(app, refetch_since))
        _update_analytics(app)

    @app.cli.command('update_evidence_thumbnails')
    @click.option('--force', is_flag=True, help='Fetch and render again, even when already done.')
    @click.option('--doi', 'dois', multiple=True, help='Only this publication DOI (repeatable).')
    def update_evidence_thumbnails(force, dois):
        """Titles and first-page thumbnails of the NeuroLibre/Evidence publications
        that datasets belong to, for the dataset page's Evidence banner. Needs
        poppler (pdftoppm) to render; only new publications are fetched unless --force."""
        import requests

        from app.search import evidence
        from app.search.models import DATSDataset

        if not dois:
            found = set()
            types_path = os.path.join(os.getcwd(), 'app/static/datasets/evidence-publication-types.json')
            try:
                with open(types_path) as f:
                    found.update(json.load(f))
            except (OSError, ValueError):
                pass
            for d in DBDataset.query.all():
                try:
                    doi = DATSDataset(d.fspath).evidencePublication
                except Exception:  # an unreadable record must not stop the rest
                    doi = None
                if doi:
                    found.add(doi)
            dois = sorted(found)
        click.echo(f"{len(dois)} Evidence publications")
        index = evidence.update(app.config['DATA_PATH'], dois,
                                get=lambda url: requests.get(url, timeout=60,
                                                             headers={'User-Agent': 'CONP-Portal (portal.conp.ca)'}),
                                force=force, log=click.echo)
        with_thumb = sum(1 for e in index.values() if e.get('thumbnail'))
        click.echo(f"Done: {len(index)} recorded, {with_thumb} with a thumbnail.")

    @app.cli.command('rename_datasets')
    @click.argument('mapping', type=click.Path(exists=True, dir_okay=False))
    @click.option('--apply', 'apply_changes', is_flag=True, default=False,
                  help='Make the changes (default: dry run, print what would change).')
    def rename_datasets(mapping, apply_changes):
        """
        Carry datasets whose submodule path changed (so their Portal id
        changed) over to the new id. MAPPING is a JSON file {old_id: new_id}.
        For each pair: the original ARK resolves to the new id again (and is
        the one the page shows), the page-view history moves across, and the
        old address redirects to the new page. A pair is skipped while the old
        id is still listed, or when the new id is not on the Portal yet.
        """
        with open(mapping) as f:
            pairs = json.load(f)
        _rename_datasets(app, pairs, apply_changes)

    @app.cli.command('backfill_dataset_views')
    @click.option('--dataset', 'dataset_ids', multiple=True,
                  help='Dataset id (projects/...); repeat for several. Default: every dataset on the Portal.')
    @click.option('--since', default=None,
                  help='First date to check (YYYY-MM-DD). Default: the dataset\'s date added, or 2020-05-01.')
    def backfill_dataset_views(dataset_ids, since):
        """
        Fetch from Matomo the daily page views a dataset is missing (days on
        which it was not on the Portal when update_analytics ran). Only
        (dataset, day) pairs without a row are added; running it again adds
        nothing twice.
        """
        _backfill_dataset_views(app, _matomo_api_baseurl(app), dataset_ids=dataset_ids or None, since=since)

    @app.cli.command('backup_analytics')
    @click.option('--to', 'dest', default=None,
                  help='Folder for the copies (default: ANALYTICS_BACKUP_PATH, else DATA_PATH/analytics/backups).')
    @click.option('--keep', default=30, show_default=True,
                  help='Daily copies to keep; the first copy of each month is always kept.')
    def backup_analytics(dest, keep):
        """
        Copy the Portal's use history to a dated folder: every Matomo and
        GitHub analytics table as CSV, the research-use files (without the
        request cache) and countries.json. GitHub keeps only 14 days of
        traffic and the tables are its only long-term record. Run daily after
        update_analytics (bin/crons/update_analytics.sh does both).
        """
        print(_backup_analytics(app, dest, keep))

    @app.cli.command('update_research_use')
    @click.option('--dry-run', is_flag=True, default=False,
                  help='Collect and print what would change, without writing anything.')
    def update_research_use(dry_run):
        """
        Papers that cite or name each dataset and each experiment (OpenAlex,
        Europe PMC, DataCite), each counted once. Writes DATA_PATH/research_use/latest.json, a dated
        snapshot, and an entry in CHANGES.md. Meant to run weekly from cron.
        """
        _update_research_use(app, dry_run)

    @app.cli.command('generate_missing_ark_ids')
    def generate_missing_ark_ids():
        """
        Wrapper to generate missing ARK identifiers
        """
        _generate_missing_ark_ids(app)


def _seed_aff_types_db(app):
    """
    Seeds the inital affiliation types
    """
    from app import db
    from app.models import AffiliationType

    for x, y in [
        ("PI", "Principal Investigator (Professor)"),
        ("RA", "Research Associate"),
        ("PD", "Post-Doctoral Fellow"),
        ("PS", "PhD Candidate"),
        ("MS", "Masters Student"),
        ("US", "Undergraduate Student"),
        ("IS", "Informatics Specialist"),
        ("CO", "Commercial Company"),
        ("OT", "Other")
    ]:
        # Check if already there
        if len(AffiliationType.query.filter(AffiliationType.name == x,
                                            AffiliationType.label == y).all()) == 0:
            at = AffiliationType(name=x, label=y)
            db.session.add(at)

    db.session.commit()


def _seed_admin_acct_db(app):
    """
    Seeds an administrator account
    Uses Config Paramters for determining Admin account
    """
    from flask_security import hash_password

    from app import db
    from app.models import AffiliationType, Role, User

    # Do not perform if the user already exists
    if len(User.query.filter(User.full_name == "CONP Admin").all()) == 0:
        print("Creating Admin User")
        # create an admin user (Not useful now, but at least we will have a user)
        user = User(
            email=app.config['ADMINS'][0],
            email_confirmed_at=datetime.utcnow(),
            password=hash_password('TestPW!'),
            active=True,
            full_name='CONP Admin',
            affiliation='CONP',
            expiration=datetime.utcnow() + timedelta(days=365),
            date_created=datetime.utcnow(),
            date_updated=datetime.utcnow()
        )
        user.affiliation_type = AffiliationType.query.filter(
            AffiliationType.name == "OT").first()

        user.roles.append(Role(name='admin'))
        user.roles.append(Role(name='member'))

        db.session.add(user)
        db.session.commit()
        print("Created Admin User!")


def _seed_test_datasets_db(app):
    """
    Seeds a set of test datasets populated from a static csv file
    """
    _update_datasets(app)
    _update_index(app, DBDataset, True)


def _is_project_dataset_path(data_path, repo_name, subdataset_path):
    from pathlib import Path

    project_dir = (Path(data_path) / repo_name / 'projects').resolve()
    candidate = Path(subdataset_path).resolve()
    return candidate != project_dir and candidate.is_relative_to(project_dir)


def _update_pipeline_data(app):
    """
    Updates from Zenodo the available pipelines
    """
    t = UpdatePipelineData()
    t.start()
    t.join()

    click.echo("Generating missing pipeline ARK identifiers...")
    _generate_missing_ark_ids(app)


def _update_datalad_objects(
    app,
    object_type: str,  # 'dataset' or 'experiment'
    repo_name: str,
    object_class: type[db.Model]
):
    import fnmatch
    import json
    import traceback
    from pathlib import Path

    from datalad import api
    from datalad.api import Dataset as DataladDataset
    from sqlalchemy import exc

    from app.models import ArkId
    from app.models import DatasetAncestry as DBDatasetAncestry

    print(f"_update_datalad_objects: Refreshing  {object_type} metadata from {repo_name}")

    datasetsdir = (Path(app.config['DATA_PATH']) / repo_name).resolve()
    datasetsdir.mkdir(parents=True, exist_ok=True)

    # DataLad owns this checkout.  Do not mix GitPython's recursive
    # submodule operations with DataLad: both try to create and update the
    # same subdataset paths, and can leave partial nested checkouts behind.
    d = DataladDataset(path=datasetsdir)
    if not d.is_installed():
        print(f"DataladDataset not installed at {datasetsdir} for {repo_name}, cloning...")
        api.clone(
            source=f'https://github.com/CONP-PCNO/{repo_name}',
            path=datasetsdir
        )
        d = DataladDataset(path=datasetsdir)

    try:
        # Fast-forward the superdataset and reset only its direct
        # subdatasets to the revisions registered by it.  The portal only
        # reads first-level project metadata, so do not descend into each
        # project's own dependency datasets.
        d.update(
            how='ff-only',
            how_subds='reset',
            follow='parentds-lazy',
            recursive=True,
            recursion_limit=1,
        )

        # Install direct subdatasets added by the update.  This is
        # idempotent for subdatasets that are already installed.
        d.install(path='', recursive=True, recursion_limit=1)
    except Exception as e:
        print("\033[91m")
        print("[ERROR  ] An exception occurred in datalad update.")
        print(e.args)
        print(traceback.format_exc())
        print("\033[0m")
        return

    print(f'[INFO   ] {repo_name} checkout updated')
    print('[INFO   ] Finding subdatasets to update')

    subdatasets = d.subdatasets()
    print(f'[INFO   ] Found {len(subdatasets)} subdatasets')
    updated_count = 0
    for ds in subdatasets:
        print('---------------------------------------------------------------------')
        print('[INFO   ] Updating ' + ds['gitmodule_url'])
        print('[INFO   ] Subdataset path: ' + ds['path'])
        subdataset = DataladDataset(path=ds['path'])
        if not subdataset.is_installed():
            try:
                api.clone(
                    source=ds['gitmodule_url'],
                    path=ds['path']
                )
                subdataset = DataladDataset(path=ds['path'])
                subdataset.install(path='')
            except Exception as e:
                print("\033[91m")
                print(
                    "[ERROR  ] An exception occurred in datalad install for " + str(ds) + ".")
                print(e.args)
                print("\033[0m")
                continue

        # The following relates to the DATS.json files
        # of the projects directory in the conp-dataset repo.
        # Skip directories that aren't projects.
        subdataset_path = Path(ds['path']).resolve()
        if not _is_project_dataset_path(app.config['DATA_PATH'], repo_name, subdataset_path):
            print(f"[ERROR  ] No matching dataset found for {ds['path']}, "
                  f"{(datasetsdir / 'projects').resolve()}")
            continue

        dirs = os.listdir(subdataset_path)
        descriptor = ''
        for file in dirs:
            if fnmatch.fnmatch(file.lower(), 'dats.json'):
                descriptor = file

        if descriptor == '':
            print("\033[91m")
            print('[ERROR  ] DATS.json file can`t be found in ' + ds['path'] + ".")
            print("\033[0m")
            continue

        try:
            # Try standard UTF-8 first
            with open(subdataset_path / descriptor, encoding='utf-8') as f:
                dats = json.load(f)
        except (UnicodeDecodeError, Exception):
            try:
                # Fallback to latin-1/cp1252 to handle legacy character encodings gracefully
                with open(subdataset_path / descriptor, encoding='latin-1') as f:
                    dats = json.load(f)
            except Exception as e:
                print("\033[91m")
                print("[ERROR  ] Descriptor file can't be read.")
                print(e.args)
                print("\033[0m")
                continue

        # use dats.json data to fill the datasets table
        # avoid duplication / REPLACE instead of insert
        dataset = object_class.query.filter_by(
            **{f"{object_type}_id": ds['gitmodule_name']}
        ).first()

        # pull the timestamp of the first commit in the git log for the dataset create date
        createDate = datetime.utcnow()
        try:
            # git_cmd = "git -C {} log --pretty=format:%ct --reverse | head -1".format(ds['path'])
            # print("[INFO   ] GIT CMD " + git_cmd)

            createTimeStamp = os.popen(
                "git -C '{}' log --pretty=format:%ct --reverse | head -1".format(ds['path'])).read()
            createDate = datetime.fromtimestamp(int(createTimeStamp))
        except Exception:
            print("[ERROR  ] Create Date couldnt be read.")

        firstMergeDate = datetime.utcnow()
        try:
            # Derive the root dataset repo (2 levels up: /.../conp-dataset)
            parent_repo = os.path.dirname(os.path.dirname(ds['path']))
            # Get the relative path of the submodule (e.g., projects/3-step_CPCA)
            sub_relpath = os.path.relpath(ds['path'], parent_repo)

            firstMergeTimeStamp = os.popen(
                "git -C '{}' log --pretty=format:%ct --reverse -- '{}' | head -1".format(
                    parent_repo,
                    sub_relpath
                )).read().strip()

            if firstMergeTimeStamp:
                firstMergeDate = datetime.fromtimestamp(int(firstMergeTimeStamp))
        except Exception:
            print("[ERROR  ] First merge date of the submodule dataset could not be read.")

        # last commit in the git log for the dataset update date
        updateDate = datetime.utcnow()
        try:
            createTimeStamp = os.popen(
                "git -C '{}' log --pretty=format:%ct | head -1".format(ds['path'])).read()
            updateDate = datetime.fromtimestamp(int(createTimeStamp))
        except Exception:
            print("[ERROR  ] Update Date couldnt be read.")

        # get the remote URL
        remoteUrl = None
        try:
            remoteUrl = os.popen(
                "git -C '{}' config --get remote.origin.url".format(ds['path'])).read()
        except Exception:
            print("[ERROR  ] Remote URL couldnt be read.")

        if dataset is None:
            dataset = object_class()
            setattr(dataset, f'{object_type}_id', ds['gitmodule_name'])
            dataset.date_created = createDate
            dataset.date_added_to_portal = firstMergeDate

        if dataset.date_created != createDate:
            dataset.date_created = createDate

        # check for dataset ancestry
        extraprops = dats.get('extraProperties', [])
        for prop in extraprops:
            if prop.get('category') == 'parent_dataset_id':
                for x in prop.get('values', []):
                    if x.get('value', None) is None:
                        continue
                    datasetAncestry = DBDatasetAncestry()
                    datasetAncestry.id = str(uuid.uuid4())
                    datasetAncestry.parent_dataset_id = 'projects/' + \
                        x.get('value', None)
                    datasetAncestry.child_dataset_id = dataset.dataset_id
                    try:
                        db.session.merge(datasetAncestry)
                        db.session.commit()
                    except exc.IntegrityError:
                        # we already have a record of this ancestry
                        db.session.rollback()

        if not dataset.date_added_to_portal:
            dataset.date_added_to_portal = firstMergeDate

        dataset.date_updated = updateDate
        dataset.fspath = ds['path']
        dataset.remoteUrl = remoteUrl
        dataset.description = dats.get(
            'description', 'No description in DATS.json')
        dataset.name = dats.get(
            'title',
            os.path.basename(getattr(dataset, f'{object_type}_id'))
        )

        db.session.merge(dataset)
        db.session.commit()
        updated_count += 1

        # if the dataset does not have an ARK identifier yet, generate it
        dataset_with_ark_id_list = [row[0] for row in db.session.query(getattr(ArkId, f'{object_type}_id')).all()]
        if getattr(dataset, f"{object_type}_id") not in dataset_with_ark_id_list:
            new_ark_id = ark_id_minter(app, object_type)
            save_ark_id_in_database(app, object_type, new_ark_id, getattr(dataset, f'{object_type}_id'))
        print('[INFO   ] ' + ds['gitmodule_name'] + ' updated.')

    print(f'[INFO   ] Updated {updated_count} of {len(subdatasets)} {object_type} records')


def _update_schema(app):
    from whoosh import index
    from whoosh.analysis import LowercaseFilter, StopFilter
    from whoosh.fields import ID, KEYWORD, NUMERIC, STORED, TEXT, Schema

    from .JsonTokenizer import JsonTokenizer

    json_analyzer = JsonTokenizer() | LowercaseFilter() | StopFilter()
    keyword_json_analyzer = JsonTokenizer(',', True) | LowercaseFilter() | StopFilter()
    publication_json_analyzer = JsonTokenizer('.', True) | LowercaseFilter() | StopFilter()
    title_json_analyzer = JsonTokenizer('^', True) | LowercaseFilter() | StopFilter()

    print('[INFO   ] Generating search schema')
    schema = Schema(
        id=STORED,
        title=KEYWORD(stored=True, commas=True, scorable=True, analyzer=title_json_analyzer),
        name=STORED,
        description=TEXT(stored=True),
        creators=KEYWORD(stored=True, commas=True, scorable=True, analyzer=keyword_json_analyzer),
        principalInvestigators=STORED,
        primaryPublications=TEXT(stored=True, analyzer=publication_json_analyzer),
        licenses=STORED,
        licenceLinks=STORED,
        version=STORED,
        authorizations=STORED,
        formats=KEYWORD(stored=True, commas=True, scorable=True, analyzer=keyword_json_analyzer),
        size=STORED,
        sources=ID(stored=True),
        privacy=STORED,
        modalities=KEYWORD(stored=True, commas=True, scorable=True, analyzer=keyword_json_analyzer),
        isAbout=KEYWORD(stored=True, commas=True, scorable=True, analyzer=keyword_json_analyzer),
        acknowledges=TEXT(stored=True, analyzer=json_analyzer),
        keywords=KEYWORD(stored=True, commas=True, scorable=True, analyzer=keyword_json_analyzer),
        origin=TEXT(stored=True, analyzer=json_analyzer),
        contacts=KEYWORD(stored=True, commas=True, scorable=True, analyzer=keyword_json_analyzer),
        downloadOptions=ID(stored=True),
        conpStatus=ID(stored=True),
        fileCount=NUMERIC(stored=True),
        subjectCount=NUMERIC(stored=True),
        derivedFrom=TEXT(stored=True, analyzer=json_analyzer),
        parentDatasetId=ID(stored=True),
        registrationPage=ID(stored=True),
        producedBy=TEXT(stored=True, analyzer=json_analyzer),
        dimensions=TEXT(stored=True, analyzer=json_analyzer),
        spatialCoverage=KEYWORD(stored=True, commas=True, scorable=True, analyzer=keyword_json_analyzer),
        dates=STORED,
        datasetPath=STORED,
        datsFilePath=STORED,
        logoFilePath=STORED,
        cBrainId=STORED,
        evidencePublication=STORED,
    )

    if not os.path.exists("index"):
        os.mkdir("index")

    return index.create_in("index", schema)


def _format_index_value(value, debug=False):
    return json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value


def _update_index(
    app,
    object_class: type[db.Model],
    schema,
):

    from app.search.models import DATSDataset

    # Always build a fresh index. The index is small (one document per
    # dataset) and Whoosh's add_document() never replaces an existing
    # document, so adding to the open index (the old behaviour without
    # --schema) listed every dataset twice after `flask update_datasets`
    # (which rebuilds) was followed by `flask update_index`. The `schema`
    # argument is kept so existing scripts and the --schema flag still work.
    ix = _update_schema(app)

    writer = ix.writer()
    datasets = DBDataset.query.order_by(DBDataset.id).all()

    with open(os.path.join(os.getcwd(), "app/static/datasets/dataset-cbrain-ids.json")) as f:
        cbrain_dataset_ids = json.load(f)
        f.close()

    for d in datasets:
        try:
            datsdataset = DATSDataset(d.fspath, dataset_id=d.dataset_id)
        except Exception:
            # If the DATS file can't be loaded, skip this dataset.
            # There should be an error message in the logs/update_datsets.log
            continue

        datasetTitle = d.name.replace("'", "").replace('"', "")
        if datasetTitle in cbrain_dataset_ids.keys():
            dataset_cbrain_id = cbrain_dataset_ids[datasetTitle]
        else:
            dataset_cbrain_id = ""

        writer.add_document(
            id=_format_index_value(d.dataset_id),
            title=_format_index_value(datasetTitle),
            name=_format_index_value(datsdataset.name),
            description=_format_index_value(datsdataset.description),
            creators=_format_index_value(datsdataset.creators),
            principalInvestigators=_format_index_value(datsdataset.principalInvestigators),
            primaryPublications=_format_index_value(datsdataset.primaryPublications),
            licenses=_format_index_value(datsdataset.licenses),
            licenceLinks=_format_index_value(datsdataset.licenceLinks),
            version=_format_index_value(datsdataset.version),
            authorizations=_format_index_value(datsdataset.authorizations),
            formats=_format_index_value(datsdataset.formats),
            size=_format_index_value(datsdataset.size),
            sources=_format_index_value(datsdataset.sources),
            privacy=_format_index_value(datsdataset.privacy),
            modalities=_format_index_value(datsdataset.modalities),
            isAbout=_format_index_value(datsdataset.isAbout),
            acknowledges=_format_index_value(datsdataset.acknowledges),
            keywords=_format_index_value(datsdataset.keywords),
            origin=_format_index_value(datsdataset.origin),
            contacts=_format_index_value(datsdataset.contacts),
            downloadOptions=_format_index_value(datsdataset.downloadOptions),
            conpStatus=_format_index_value(datsdataset.conpStatus),
            fileCount=_format_index_value(datsdataset.fileCount),
            subjectCount=_format_index_value(datsdataset.subjectCount),
            derivedFrom=_format_index_value(datsdataset.derivedFrom),
            parentDatasetId=_format_index_value(datsdataset.parentDatasetId),
            registrationPage=_format_index_value(datsdataset.registrationPage),
            producedBy=_format_index_value(datsdataset.producedBy),
            dimensions=_format_index_value(datsdataset.dimensions),
            spatialCoverage=_format_index_value(datsdataset.spatialCoverage),
            dates=_format_index_value(datsdataset.dates),
            datasetPath=_format_index_value(d.fspath),
            datsFilePath=_format_index_value(datsdataset.DatsFilepath),
            logoFilePath=_format_index_value(datsdataset.LogoFilepath),
            cBrainId=dataset_cbrain_id,
            evidencePublication=_format_index_value(datsdataset.evidencePublication),
        )

    writer.commit()


RETIRED_REASON = 'Removed from the CONP catalogue (no longer listed in conp-dataset).'


def _submodule_names(repo_dir):
    """The submodule names in a superdataset's .gitmodules (the names
    update_datasets stores as dataset_id, e.g. "projects/bigbrain-datalad",
    which may differ from the folder). Empty when it can't be read."""
    import subprocess

    gitmodules = os.path.join(str(repo_dir), '.gitmodules')
    if not os.path.isfile(gitmodules):
        return set()
    try:
        out = subprocess.run(
            ['git', 'config', '--file', gitmodules, '--name-only', '--get-regexp', r'^submodule\..*\.path$'],
            capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return set()
    names = set()
    for key in out.splitlines():
        key = key.strip()
        if key.startswith('submodule.') and key.endswith('.path'):
            names.add(key[len('submodule.'):-len('.path')])
    return names


def _stale_datasets(app):
    """Dataset rows whose dataset_id conp-dataset no longer lists, or None
    when conp-dataset's .gitmodules can't be read (never treat that as
    "everything is stale")."""
    from pathlib import Path

    names = _submodule_names(Path(app.config['DATA_PATH']) / 'conp-dataset')
    if not names:
        return None
    return [d for d in DBDataset.query.order_by(DBDataset.dataset_id).all() if d.dataset_id not in names]


def _report_stale_datasets(app):
    """After update_datasets: name the rows conp-dataset no longer lists
    (update_datasets adds and updates rows but never removes one)."""
    try:
        stale = _stale_datasets(app)
    except Exception as e:  # a report must never fail the update
        print(f"[WARNING] Could not check for removed datasets: {e}")
        return
    if stale:
        print(f"[WARNING] {len(stale)} dataset(s) are no longer in conp-dataset but still on the Portal:")
        for d in stale:
            print(f"[WARNING]   {d.dataset_id}")
        print("[WARNING] Run `flask prune_datasets` to review them, then `flask prune_datasets --apply`.")


def _first_merge_date(repo_dir, path):
    """Date of the first commit in conp-dataset that touched `path`, or None."""
    try:
        stamp = subprocess.run(['git', '-C', repo_dir, 'log', '--reverse', '--pretty=format:%ct', '--', path],
                               capture_output=True, text=True, timeout=120).stdout.split()
        return datetime.fromtimestamp(int(stamp[0])) if stamp else None
    except Exception:
        return None


RENAMED_REASON = 'Renamed: the dataset moved to a new address in conp-dataset (same data).'


def _rename_datasets(app, pairs, apply_changes=False):
    """Move ARKs, page-view history and the old address of renamed datasets
    to their new ids (see `flask rename_datasets`). Returns {old: status}."""
    from app import db
    from app.models import ArkId, RetiredDataset
    from app.models import MatomoDailyGetDatasetPageViewsSummary as Views

    done = {}
    for old_id, new_id in pairs.items():
        if old_id == new_id:
            continue
        if DBDataset.query.filter_by(dataset_id=old_id).first() is not None:
            done[old_id] = 'skipped: the old id is still listed (remove it from conp-dataset, prune, then re-run)'
        elif DBDataset.query.filter_by(dataset_id=new_id).first() is None:
            done[old_id] = 'skipped: the new id is not on the Portal'
        else:
            arks = ArkId.query.filter_by(dataset_id=old_id).all()
            views = Views.query.filter_by(dataset_id=old_id).all()
            done[old_id] = f'{len(arks)} ARK(s), {len(views)} day(s) of views'
            # "Added" comes from the first conp-dataset commit touching the
            # folder, so the new folder reads as added on the rename day: take
            # the old folder's first commit instead.
            new_row = DBDataset.query.filter_by(dataset_id=new_id).first()
            first = _first_merge_date(os.path.join(app.config['DATA_PATH'], 'conp-dataset'), old_id)
            if first is not None and (new_row.date_added_to_portal is None or first < new_row.date_added_to_portal):
                done[old_id] += f', added {new_row.date_added_to_portal:%Y-%m-%d} -> {first:%Y-%m-%d}' \
                    if new_row.date_added_to_portal else f', added -> {first:%Y-%m-%d}'
                if apply_changes:
                    new_row.date_added_to_portal = first
            if apply_changes:
                for a in arks:
                    a.dataset_id = new_id
                have = {v.date: v for v in Views.query.filter_by(dataset_id=new_id)}
                for v in views:
                    same_day = have.get(v.date)
                    if same_day is None:
                        v.dataset_id = new_id
                    else:   # both addresses were visited that day: add the counts
                        for field in ('nb_hits', 'nb_visits', 'nb_uniq_visitors', 'sum_time_spent'):
                            setattr(same_day, field, (getattr(same_day, field) or 0) + (getattr(v, field) or 0))
                        db.session.delete(v)
                retired = RetiredDataset.query.filter_by(dataset_id=old_id).first()
                if retired is None:
                    retired = RetiredDataset(dataset_id=old_id, retired_on=datetime.utcnow())
                    db.session.add(retired)
                retired.name = retired.name or DBDataset.query.filter_by(dataset_id=new_id).first().name
                retired.reason = RENAMED_REASON
                retired.replaced_by = new_id
        print(f'  {old_id} -> {new_id}: {done[old_id]}')
    if apply_changes:
        db.session.commit()
        print(f'[INFO   ] {sum(1 for v in done.values() if not v.startswith("skipped"))} dataset(s) carried over.')
    else:
        print('[INFO   ] Dry run: nothing changed. Add --apply to make these changes.')
    return done


def _prune_datasets(app, apply_changes=False, reason=None, replaced_by=None, force=False):
    """List, or remove, the datasets conp-dataset no longer lists.

    Removing one deletes its `datasets` and `dataset_ancestry` rows and adds
    a `retired_dataset` record. Its ARK row is never touched, so the ARK
    keeps resolving (to the retired record). The search index is rebuilt
    afterwards. Returns the list of dataset_ids concerned."""
    from app import db
    from app.models import ArkId, DatasetAncestry, RetiredDataset

    stale = _stale_datasets(app)
    if stale is None:
        print("[ERROR  ] conp-dataset's .gitmodules can't be read; nothing done.")
        return []
    if replaced_by and DBDataset.query.filter_by(dataset_id=replaced_by).first() is None:
        print(f"[ERROR  ] --replaced-by {replaced_by} is not a dataset on the Portal; nothing done.")
        return []
    total = DBDataset.query.count()
    print(f"[INFO   ] {len(stale)} of {total} dataset rows are no longer in conp-dataset.")
    for d in stale:
        ark = db.session.query(ArkId.ark_id).filter_by(dataset_id=d.dataset_id).order_by(ArkId.id).first()
        on_disk = bool(d.fspath) and os.path.isdir(d.fspath)
        print(f"  {d.dataset_id} | {d.name} | {ark[0] if ark else 'no ARK'} | folder {'present' if on_disk else 'gone'}")
    ids = [d.dataset_id for d in stale]
    if not apply_changes:
        if stale:
            print("[INFO   ] Dry run: nothing changed. Add --apply to remove these rows (their ARKs are kept).")
        return ids
    if total and len(stale) > total / 4 and not force:
        print("[ERROR  ] More than a quarter of the datasets would be removed; nothing done. "
              "Check conp-dataset's checkout, or add --force.")
        return []
    for d in stale:
        if RetiredDataset.query.filter_by(dataset_id=d.dataset_id).first() is None:
            db.session.add(RetiredDataset(dataset_id=d.dataset_id, name=d.name,
                                          retired_on=datetime.utcnow(), reason=reason or RETIRED_REASON,
                                          replaced_by=replaced_by))
        DatasetAncestry.query.filter(
            (DatasetAncestry.child_dataset_id == d.dataset_id) | (DatasetAncestry.parent_dataset_id == d.dataset_id)
        ).delete(synchronize_session=False)
        db.session.delete(d)
    db.session.commit()
    print(f"[INFO   ] Removed {len(ids)} dataset row(s); their ARKs now show a \"retired\" page.")
    if ids:
        _update_index(app, DBDataset, True)
    return ids


def _update_datasets(app):
    """
    Refreshes metadata from conp-dataset.
    """
    _update_datalad_objects(app, "dataset", "conp-dataset", DBDataset)


def _update_experiments(app):
    """
    Refreshes metadata from conp-experiments.
    """
    _update_datalad_objects(app, "experiment", "conp-experiments", DBExperiment)


def _matomo_api_baseurl(app):
    from urllib.parse import quote

    matomo_server_url = app.config['MATOMO_SERVER_URL']
    matomo_site_id = app.config['MATOMO_SITE_ID']
    matomo_token_auth = app.config['MATOMO_TOKEN_AUTH']
    # Every query shares the segment, so visits, page views, searches, downloads
    # and countries leave out the same visits (see MATOMO_SEGMENT in config.py).
    segment = (app.config.get('MATOMO_SEGMENT') or '').strip()

    return f"https://{matomo_server_url}/?module=API" \
           f"&idSite={matomo_site_id}" \
           f"&token_auth={matomo_token_auth}" \
           f"&format=json" \
           f"&filter_limit=-1" \
           + (f"&segment={quote(segment, safe='')}" if segment else "")


MATOMO_DAILY_TABLES = (
    'matomo_daily_visits_summary', 'matomo_daily_get_page_urls_summary',
    'matomo_daily_dataset_page_views_summary', 'matomo_daily_portal_download_summary',
    'matomo_daily_site_keyword_searches_summary',
)


def _refetch_matomo_since(app, since):
    """Back up the analytics tables, then delete the Matomo daily rows dated SINCE
    or later, so the next update_analytics fetches those days again. GitHub
    traffic is left alone (it does not come from Matomo)."""
    from sqlalchemy import inspect, text

    since = datetime.strptime(since, '%Y-%m-%d').date().isoformat()
    print(_backup_analytics(app))
    present = set(inspect(db.engine).get_table_names())
    deleted = {}
    for table in MATOMO_DAILY_TABLES:
        if table in present:
            result = db.session.execute(text(f'DELETE FROM {table} WHERE date >= :since'), {'since': since})
            deleted[table] = result.rowcount
    db.session.commit()
    total = sum(deleted.values())
    return f'Matomo rows from {since} on deleted ({total:,} in {len(deleted)} tables); fetching them again.'


ANALYTICS_TABLES = (
    'matomo_daily_visits_summary', 'matomo_daily_get_page_urls_summary',
    'matomo_daily_dataset_page_views_summary', 'matomo_daily_portal_download_summary',
    'matomo_daily_site_keyword_searches_summary', 'github_daily_clones_count', 'github_daily_views_count',
)


def _backup_analytics(app, dest=None, keep=30, today=None):
    """Write DEST/YYYY-MM-DD/ (tables as gzipped CSV, research_use/, countries.json),
    prune old daily copies, and return a one-line summary."""
    import csv
    import gzip
    import re
    import shutil

    from sqlalchemy import inspect, text

    data_path = app.config['DATA_PATH']
    dest = dest or app.config.get('ANALYTICS_BACKUP_PATH') or os.path.join(data_path, 'analytics', 'backups')
    day = (today or datetime.today().date()).isoformat()
    out = os.path.join(dest, day)
    tmp = out + '.partial'
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)

    rows_written = {}
    present = set(inspect(db.engine).get_table_names())
    for table in ANALYTICS_TABLES:
        if table not in present:
            continue
        result = db.session.execute(text(f'SELECT * FROM {table}'))
        with gzip.open(os.path.join(tmp, table + '.csv.gz'), 'wt', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(result.keys())
            n = 0
            for row in result:
                writer.writerow(row)
                n += 1
        rows_written[table] = n

    research = os.path.join(data_path, 'research_use')
    if os.path.isdir(research):
        shutil.copytree(research, os.path.join(tmp, 'research_use'), ignore=shutil.ignore_patterns('cache'))
    countries = os.path.join(data_path, 'analytics', 'countries.json')
    if os.path.exists(countries):
        shutil.copy2(countries, os.path.join(tmp, 'countries.json'))

    shutil.rmtree(out, ignore_errors=True)
    os.replace(tmp, out)

    # Keep the newest `keep` daily copies and the first copy of every month.
    days = sorted(d for d in os.listdir(dest) if re.fullmatch(r'\d{4}-\d{2}-\d{2}', d))
    first_of_month = {}
    for d in days:
        first_of_month.setdefault(d[:7], d)
    removed = 0
    for d in days[:-keep] if keep > 0 else []:
        if first_of_month[d[:7]] != d:
            shutil.rmtree(os.path.join(dest, d), ignore_errors=True)
            removed += 1

    warn = '' if (dest != os.path.join(data_path, 'analytics', 'backups')) else \
        ' (under DATA_PATH: set ANALYTICS_BACKUP_PATH to a backed-up folder)'
    total = sum(rows_written.values())
    return (f'Analytics history copied to {out}{warn}: {len(rows_written)} tables, {total:,} rows'
            f'{", research use" if os.path.isdir(research) else ""}'
            f'{", countries" if os.path.exists(countries) else ""}; {removed} old copies removed.')


def _update_analytics(app):
    """
    Updates analytics table using Matomo API endpoints.

    Each step runs on its own: one that fails (a Matomo outage, a value the
    database refuses) is reported, its unsaved rows are dropped, and the other
    steps still run. The command ends with exit status 1 when any step failed,
    so cron mail and logs show it.
    """

    matomo_api_baseurl = _matomo_api_baseurl(app)
    since = str((datetime.today() - timedelta(days=VIEWS_RECHECK_DAYS)).date())
    steps = [
        ('visits', lambda: _update_analytics_matomo_visits_summary(app, matomo_api_baseurl)),
        ('page URLs', lambda: _update_analytics_matomo_get_page_urls_summary(app, matomo_api_baseurl)),
        ('dataset page views', lambda: _update_analytics_matomo_get_daily_dataset_views_summary(app, matomo_api_baseurl)),
        # A day counts as done once any dataset has views for it, so a dataset
        # that was off the Portal that day (an unreadable record, a dataset
        # added late) would never get them: look again over the last two weeks.
        ('dataset views re-check', lambda: _backfill_dataset_views(app, matomo_api_baseurl, since=since)),
        ('site searches', lambda: _update_analytics_matomo_get_daily_keyword_searches_summary(app, matomo_api_baseurl)),
        ('downloads', lambda: _update_analytics_matomo_get_daily_portal_download_summary(app, matomo_api_baseurl)),
        ('GitHub traffic', lambda: _update_github_traffic_counts(app)),
        ('countries', lambda: _update_analytics_matomo_countries(app, matomo_api_baseurl)),
    ]
    failed = []
    for name, step in steps:
        try:
            step()
        except Exception as e:
            db.session.rollback()
            failed.append(name)
            print(f'[ERROR  ] Analytics step "{name}" failed: {str(e).splitlines()[0][:300]}')

    # Build the Analytics page now, so nobody waits for it after the update.
    from app.analytics.page import PERIODS, rebuild
    with app.test_request_context('/analytics'):
        for period in PERIODS:
            try:
                rebuild(period)
                print(f'[INFO   ] Analytics page rebuilt ({period})')
            except Exception as e:
                print(f'Analytics page not rebuilt ({period}): {e}')
    if failed:
        print(f'[ERROR  ] update_analytics: {len(failed)} step(s) failed: {", ".join(failed)}')
        raise SystemExit(1)


def _update_analytics_matomo_countries(app, matomo_api_baseurl):
    """Visits by country over the last 12 complete months, for the Analytics
    page's map and table: DATA_PATH/analytics/countries.json."""
    import requests

    today = datetime.today().date()
    end = today.replace(day=1) - timedelta(days=1)
    start = (end.replace(day=1) - timedelta(days=330)).replace(day=1)
    url = f"{matomo_api_baseurl}&method=UserCountry.getCountry&period=range&date={start},{end}"
    try:
        rows = requests.get(url, timeout=60).json()
    except Exception as e:
        print(f"Countries not updated: {e}")
        return
    if not isinstance(rows, list):
        print(f"Countries not updated: {str(rows)[:200]}")
        return
    out_dir = os.path.join(app.config['DATA_PATH'], 'analytics')
    os.makedirs(out_dir, exist_ok=True)
    keep = [{'label': r.get('label'), 'code': r.get('code'), 'nb_visits': r.get('nb_visits', 0)} for r in rows]
    with open(os.path.join(out_dir, 'countries.json'), 'w') as f:
        json.dump({'period': f'{start} – {end}', 'rows': keep}, f, indent=1)


def _update_analytics_matomo_visits_summary(app, matomo_api_baseurl):
    """
    Function to update specifically the Matomo visits summary
    queried from the Matomo API endpoint VisitsSummary.

    Note: gather stats only until the day before the current
    day since stats are still being gathered by Matomo for the
    current day.
    """

    import requests

    from app import db
    from app.models import MatomoDailyVisitsSummary

    # grep the dates already inserted into the database
    db_results = db.session.query(MatomoDailyVisitsSummary.date).all()
    dates_in_database = [row[0] for row in db_results]

    # determines which dates are missing from the database and could be queried on Matomo
    dates_to_process = determine_dates_to_query_on_matomo(dates_in_database)

    # for each date to process, query Matomo and insert response into the database
    for date in dates_to_process:
        matomo_query = f"{matomo_api_baseurl}" \
                       f"&method=VisitsSummary.get" \
                       f"&period=day" \
                       f"&date={date}"
        response = requests.get(matomo_query).json()

        if not response:
            continue

        visits_summary = MatomoDailyVisitsSummary()
        visits_summary.date = date
        visits_summary.avg_time_on_site = response['avg_time_on_site']
        visits_summary.bounce_count = response['bounce_count']
        visits_summary.max_actions = response['max_actions']
        visits_summary.nb_actions = response['nb_actions']
        visits_summary.nb_actions_per_visit = response['nb_actions_per_visit']
        visits_summary.nb_uniq_visitors = response['nb_uniq_visitors']
        visits_summary.nb_users = response['nb_users']
        visits_summary.nb_visits = response['nb_visits']
        visits_summary.nb_visits_converted = response['nb_visits_converted']
        visits_summary.sum_visit_length = response['sum_visit_length']

        db.session.merge(visits_summary)
        db.session.commit()
        print(f'[INFO   ] Inserted Matomo visits summary for {date}')


def _update_analytics_matomo_get_page_urls_summary(app, matomo_api_baseurl):
    """
    Function to update specifically the Matomo visited page URLs summary
    queried from the Matomo API endpoint Actions.getPageUrls.

    This will get the URLs for all pages except for the dataset specific
    pages. This will be done by a different function in a different table...

    Note: gather stats only until the day before the current
    day since stats are still being gathered by Matomo for the
    current day.
    """

    import requests

    from app import db
    from app.models import MatomoDailyGetPageUrlsSummary

    # grep the dates already inserted into the database
    date_field = MatomoDailyGetPageUrlsSummary.date
    db_results = db.session.query(date_field).distinct(date_field).all()
    dates_in_database = [row[0] for row in db_results]

    # determines which dates are missing from the database and could be queried on Matomo
    dates_to_process = determine_dates_to_query_on_matomo(dates_in_database)

    # for each date to process, query Matomo API and insert response into the database
    for date in dates_to_process:
        matomo_query = f"{matomo_api_baseurl}" \
                       f"&method=Actions.getPageUrls" \
                       f"&period=day" \
                       f"&date={date}"
        response = requests.get(matomo_query).json()

        if not response:
            # if no response, then there are no stats for that date.
            # enter the date in the table so that this date is not
            # reprocessed at the next run of analytics updates
            page_summary = MatomoDailyGetPageUrlsSummary()
            page_summary.date = date
            db.session.merge(page_summary)
            db.session.commit()
            continue

        for page in response:
            url = page['url'] if 'url' in page.keys() else None
            uniq_visitors = page['nb_uniq_visitors'] if 'nb_uniq_visitors' in page.keys() else None
            page_summary = MatomoDailyGetPageUrlsSummary()
            page_summary.date = date
            page_summary.url = url
            page_summary.label = page['label']
            page_summary.nb_hits = page['nb_hits']
            page_summary.nb_visits = page['nb_visits']
            page_summary.nb_uniq_visitors = uniq_visitors
            page_summary.sum_time_spent = page['sum_time_spent']
            page_summary.avg_time_on_page = page['avg_time_on_page']

            db.session.merge(page_summary)
            db.session.commit()

        print(f'[INFO   ] Inserted Matomo visits per page URL for {date}')


def _update_analytics_matomo_get_daily_dataset_views_summary(app, matomo_api_baseurl):
    """
    Function to update specifically the Matomo daily dataset views summary
    queried from the Matomo API endpoint Actions.getPageUrl for each dataset_id.

    Note: gather stats only until the day before the current
    day since stats are still being gathered by Matomo for the
    current day.
    """
    import requests

    from app import db
    from app.models import Dataset as DBDataset
    from app.models import MatomoDailyGetDatasetPageViewsSummary

    # grep the dates already inserted into the database
    date_field = MatomoDailyGetDatasetPageViewsSummary.date
    db_results = db.session.query(date_field).distinct(date_field).all()
    dates_in_database = [row[0] for row in db_results]

    # determines which dates are missing from the database and could be queried on Matomo
    dates_to_process = determine_dates_to_query_on_matomo(dates_in_database)

    # get the list of dataset_id_list to process
    dataset_id_list = [row[0] for row in db.session.query(DBDataset.dataset_id).all()]

    # for each date and each dataset, query Matomo for the view stats
    for date in dates_to_process:
        date_inserted = False
        for dataset_id in dataset_id_list:
            page_url = f"https://portal.conp.ca/dataset?id={dataset_id}"
            matomo_query = f"{matomo_api_baseurl}" \
                           f"&method=Actions.getPageUrl" \
                           f"&period=day" \
                           f"&date={date}" \
                           f"&pageUrl={page_url}"
            response = requests.get(matomo_query).json()

            if not response:
                continue

            views_summary = MatomoDailyGetDatasetPageViewsSummary()
            views_summary.date = date
            views_summary.dataset_id = dataset_id
            views_summary.url = response[0]['url']
            views_summary.label = response[0]['label']
            views_summary.nb_hits = response[0]['nb_hits']
            views_summary.nb_visits = response[0]['nb_visits']
            views_summary.nb_uniq_visitors = response[0]['nb_uniq_visitors']
            views_summary.sum_time_spent = response[0]['sum_time_spent']
            views_summary.avg_time_on_page = response[0]['avg_time_on_page']

            db.session.merge(views_summary)
            db.session.commit()

            date_inserted = True
            print(f'[INFO   ] Inserted Matomo number of views for {dataset_id} on {date}')

        # if no stats existed for that date, then add a row to the table
        # with empty values so that the script does not reprocess that date
        if not date_inserted:
            views_summary = MatomoDailyGetDatasetPageViewsSummary()
            views_summary.date = date
            db.session.merge(views_summary)
            db.session.commit()


def _update_analytics_matomo_get_daily_portal_download_summary(app, matomo_api_baseurl):
    """
    Function to update specifically the Matomo daily download summary
    queried from the Matomo API endpoint Actions.getDownloads.

    Note: gather stats only until the day before the current
    day since stats are still being gathered by Matomo for the
    current day.
    """
    import requests

    from app import db
    from app.models import MatomoDailyGetPortalDownloadSummary

    # grep the dates already inserted into the database
    date_field = MatomoDailyGetPortalDownloadSummary.date
    db_results = db.session.query(date_field).distinct(date_field).all()
    dates_in_database = [row[0] for row in db_results]

    # determines which dates are missing from the database and could be queried on Matomo
    dates_to_process = determine_dates_to_query_on_matomo(dates_in_database)

    # for each date query Matomo for the download stats
    for date in dates_to_process:
        matomo_query = f"{matomo_api_baseurl}" \
                       f"&method=Actions.getDownloads" \
                       f"&period=day" \
                       f"&date={date}" \
                       f"&expanded=1"
        response = requests.get(matomo_query).json()

        if not response:
            download_summary = MatomoDailyGetPortalDownloadSummary()
            download_summary.date = date
            db.session.merge(download_summary)
            db.session.commit()
            continue

        for category in response:
            for downloaded_item in category['subtable']:
                download_summary = MatomoDailyGetPortalDownloadSummary()
                download_summary.date = date
                download_summary.url = downloaded_item['url']
                download_summary.label = downloaded_item['label']
                download_summary.nb_hits = downloaded_item['nb_hits']
                download_summary.nb_visits = downloaded_item['nb_visits']
                download_summary.nb_uniq_visitors = downloaded_item['nb_uniq_visitors']
                download_summary.sum_time_spent = downloaded_item['sum_time_spent']
                download_summary.segment = downloaded_item['segment']

                db.session.merge(download_summary)
                db.session.commit()

                label = downloaded_item['label']
                print(f'[INFO   ] Inserted Matomo number of portal downloads for {label} on {date}')


def _update_analytics_matomo_get_daily_keyword_searches_summary(app, matomo_api_baseurl):
    """
    Function to update specifically the Matomo daily keyword search summary
    queried from the Matomo API endpoint Actions.getSiteSearchKeywords.

    Note: gather stats only until the day before the current
    day since stats are still being gathered by Matomo for the
    current day.
    """
    import requests

    from app import db
    from app.models import MatomoDailyGetSiteSearchKeywords

    # grep the dates already inserted into the database
    date_field = MatomoDailyGetSiteSearchKeywords.date
    db_results = db.session.query(date_field).distinct(date_field).all()
    dates_in_database = [row[0] for row in db_results]

    # determines which dates are missing from the database and could be queried on Matomo
    dates_to_process = determine_dates_to_query_on_matomo(dates_in_database)

    # for each date to process, query Matomo API and insert response into the database
    for date in dates_to_process:
        matomo_query = f"{matomo_api_baseurl}" \
                       f"&method=Actions.getSiteSearchKeywords" \
                       f"&period=day" \
                       f"&date={date}"
        response = requests.get(matomo_query).json()

        if not response:
            # if no response, then there are no stats for that date.
            # enter the date in the table so that this date is not
            # reprocessed at the next run of analytics updates
            keyword_summary = MatomoDailyGetSiteSearchKeywords()
            keyword_summary.date = date
            db.session.merge(keyword_summary)
            db.session.commit()

        for keyword in response:
            exit_nb_visits = keyword['exit_nb_visits'] \
                if 'exit_nb_visits' in keyword.keys() else None
            keyword_summary = MatomoDailyGetSiteSearchKeywords()
            keyword_summary.date = date
            keyword_summary.avg_time_on_page = keyword['avg_time_on_page']
            keyword_summary.bounce_rate = keyword['bounce_rate']
            keyword_summary.exit_nb_visits = exit_nb_visits
            keyword_summary.exit_rate = keyword['exit_rate']
            keyword_summary.label = keyword['label']
            keyword_summary.nb_hits = keyword['nb_hits']
            keyword_summary.nb_pages_per_search = keyword['nb_pages_per_search']
            keyword_summary.nb_visits = keyword['nb_visits']
            keyword_summary.segment = keyword['segment']
            keyword_summary.sum_time_spent = keyword['sum_time_spent']

            db.session.merge(keyword_summary)
            db.session.commit()

        print(f'[INFO   ] Inserted Matomo search keywords summary for {date}')


VIEWS_RECHECK_DAYS = 14
_PORTAL_START = '2020-05-01'


def _backfill_dataset_views(app, matomo_api_baseurl, dataset_ids=None, since=None, get=None):
    """Add the daily page views each dataset is missing, one Matomo request
    per dataset for the whole period (period=day with a date range answers
    {day: [row] or []}). Only days already processed by update_analytics
    (up to yesterday) are checked, and only (dataset, day) pairs without a
    row are added. Returns the number of rows added."""
    from app.models import MatomoDailyGetDatasetPageViewsSummary as Views

    if get is None:
        import requests

        def get(url):
            return requests.get(url, timeout=300).json()

    end = str((datetime.today() - timedelta(days=1)).date())
    rows = DBDataset.query.order_by(DBDataset.dataset_id)
    if dataset_ids:
        rows = rows.filter(DBDataset.dataset_id.in_(list(dataset_ids)))
    added = 0
    for d in rows.all():
        start = since or (str(d.date_added_to_portal.date()) if d.date_added_to_portal else _PORTAL_START)
        start = max(start, _PORTAL_START)
        if start > end:
            continue
        have = {r[0] for r in db.session.query(Views.date).filter(Views.dataset_id == d.dataset_id)}
        page_url = f"https://portal.conp.ca/dataset?id={d.dataset_id}"
        url = f"{matomo_api_baseurl}&method=Actions.getPageUrl&period=day&date={start},{end}&pageUrl={page_url}"
        try:
            answer = get(url)
        except Exception as e:   # one dataset failing must not stop the others
            print(f'[WARNING] Matomo views for {d.dataset_id} not fetched: {e}')
            continue
        if not isinstance(answer, dict):
            print(f'[WARNING] Unexpected Matomo answer for {d.dataset_id}: {str(answer)[:200]}')
            continue
        n = 0
        for date, day_rows in sorted(answer.items()):
            if date in have or not day_rows:
                continue
            r = day_rows[0]
            db.session.add(Views(
                date=date, dataset_id=d.dataset_id, url=r.get('url'), label=r.get('label'),
                nb_hits=r.get('nb_hits', 0), nb_visits=r.get('nb_visits', 0),
                nb_uniq_visitors=r.get('nb_uniq_visitors'), sum_time_spent=r.get('sum_time_spent'),
                avg_time_on_page=r.get('avg_time_on_page')))
            n += 1
        if n:
            db.session.commit()
            print(f'[INFO   ] {d.dataset_id}: {n} missing day(s) of views added')
        added += n
    print(f'[INFO   ] Dataset views backfill: {added} row(s) added')
    return added


def determine_dates_to_query_on_matomo(dates_in_database):
    """
    Determines which dates need to be queried on Matomo to update the dataset.
    """

    from datetime import datetime, timedelta

    # determines which dates are missing from the database and could be queried on Matomo
    # NOTE: start date was set to 2020-05-01 as May is when the portal started to be live
    start_date = datetime.strptime('2020-05-01', '%Y-%m-%d').date()
    end_date = (datetime.today() - timedelta(1)).date()
    delta = timedelta(days=1)
    dates_to_process = []
    while start_date <= end_date:
        if str(start_date) not in dates_in_database:
            dates_to_process.append(str(start_date))
        start_date += delta

    return dates_to_process


def _generate_missing_ark_ids(app):
    """
    Generates ARK identifiers for datasets that do not have yet an ARK ID.
    """

    from app import db
    from app.models import ArkId
    from app.models import Dataset as DBDataset
    from app.pipelines.pipelines import get_pipelines_from_cache

    pipelines = get_pipelines_from_cache()

    dataset_id_list = [row[0] for row in db.session.query(DBDataset.dataset_id).all()]
    dataset_with_ark_id_list = [row[0] for row in db.session.query(ArkId.dataset_id).all()]
    pipeline_id_list = [row['ID'] for row in pipelines]
    pipeline_with_ark_id_list = [row[0] for row in db.session.query(ArkId.pipeline_id).all()]

    for dataset_id in dataset_id_list:
        if dataset_id not in dataset_with_ark_id_list:
            new_ark_id = ark_id_minter(app, 'dataset')
            save_ark_id_in_database(app, 'dataset', new_ark_id, dataset_id)

    for pipeline_id in pipeline_id_list:
        if pipeline_id not in pipeline_with_ark_id_list:
            new_ark_id = ark_id_minter(app, 'pipeline')
            save_ark_id_in_database(app, 'pipeline', new_ark_id, pipeline_id)


def ark_id_minter(
    app,
    ark_id_type: str  # 'dataset', 'pipeline', or 'experiment'
):
    """
    Generates ARK identifiers for datasets and pipelines that do not have yet an ARK ID.

    :param ark_id_type: "dataset", "pipeline", or "experiment"
     :type ark_id_type: str

    :return: a new minted ARK identifier
    """

    from app import db
    from app.models import ArkId
    from app.services.pynoid import mint

    # arkid shoulder will be d7 for datasets and p7 for pipelines
    template = 'd7.reeeeeeedeeedeeek' if ark_id_type == 'dataset' else ('p7.reeeeeeedeeedeeek' if ark_id_type == 'pipeline' else 'e7.reeeeeeedeeedeeek')
    new_ark_id = mint(
        template=template,
        scheme='ark:/',
        naa=app.config["ARK_CONP_NAAN"]
    )

    # remint ARK ID until we get an ARK ID not already present in `ark_id` table
    # get the list of existing ARK IDs
    already_used_ark_id_list = [row[0] for row in db.session.query(ArkId.ark_id).all()]
    while new_ark_id in already_used_ark_id_list:
        new_ark_id = ark_id_minter(app, ark_id_type)

    return new_ark_id


def save_ark_id_in_database(app, ark_id_type, new_ark_id, source_id):

    from app import db
    from app.models import ArkId

    # get the list of existing ARK IDs
    already_used_ark_id_list = [row[0] for row in db.session.query(ArkId.ark_id).all()]

    # if the new ARK identifier does not already exist, add an entry in the ark_id table
    if new_ark_id not in already_used_ark_id_list:
        ark_id_summary = ArkId()
        ark_id_summary.ark_id = new_ark_id
        ark_id_summary.dataset_id = source_id if ark_id_type == "dataset" else None
        ark_id_summary.pipeline_id = source_id if ark_id_type == "pipeline" else None
        ark_id_summary.experiment_id = source_id if ark_id_type == "experiment" else None

        db.session.merge(ark_id_summary)
        db.session.commit()
        print(f'[INFO   ] Created ARK ID {new_ark_id} for {ark_id_type} {source_id}')


def _update_github_traffic_counts(app):
    """
    Logic to update the GitHub traffic count tables of the portal to save
    traffic information in our local database (clone and view counts).

    Updates the following two tables based on GitHub API calls:
      - github_daily_views_count
      - github_daily_clones_count (a.k.a. DataLad download count estimation)

    Warnings on major confounding factors in the number of dataset clones:
      - the daily tests run on Circle CI create multiple clones per day (which
      explains why there is always at least 1 unique clone counted per dataset
      every day)
      - the archiver and other automated script run by CONP contributes to the
      number of clones every time a dataset is updated (including DATS and
      README updates)
      - CONP developers also contribute to the number of clones when testing,
      updating or downloading datasets
    """

    from pathlib import Path

    import git

    from app import db
    from app.models import GithubDailyClonesCount, GithubDailyViewsCount

    # @todo: remove PyGithub dependency. the only place this is used is g.get_repo
    # @todo: check if the path exists.
    datasetsdir = Path(app.config['DATA_PATH']) / 'conp-dataset'
    try:
        repo = git.Repo(datasetsdir)
    except git.exc.InvalidGitRepositoryError:
        print(f'[ERROR  ] Invalid Git repository at {datasetsdir}')
        # @todo: this should never clone the repo, that job is for update_datasets() and it should be called before this function. If the repo is not there, we should skip the analytics update.
        repo = git.Repo.clone_from(
            'https://github.com/CONP-PCNO/conp-dataset',
            datasetsdir,
            branch='master'
        )

    # loop through the list of submodules present in CONP-PCNO/conp-dataset.git
    for submodule in repo.submodules:
        print('--------------------------------------------------------------')
        print(f'[INFO   ] Processing GitHub analytics for {submodule.name} ({submodule.url})')
        sub_repo = submodule.url.replace('https://github.com/', '').replace('.git', '')
        if sub_repo.startswith('CONP-PCNO/'):
            # skip the repos under the CONP-PCNO organization as they are not datasets
            print(f'[INFO   ] Skipping {sub_repo} as it is under the CONP-PCNO organization')
            continue

        # query the GitHub analytics API for number of clones and views
        daily_stat_dict = _get_repo_analytics(app, sub_repo)
        if not daily_stat_dict:
            print(f'[ERROR  ] No analytics data found for {sub_repo}')
            continue

        # get the list of dates already in the database for this repo
        dates_in_db_dict = {}
        db_clones_results = db.session.query(GithubDailyClonesCount.date).filter_by(repo=sub_repo).all()
        dates_in_db_dict['clones'] = [row[0] for row in db_clones_results]
        db_views_results = db.session.query(GithubDailyViewsCount.date).filter_by(repo=sub_repo).all()
        dates_in_db_dict['views'] = [row[0] for row in db_views_results]

        # loop through results returned by GitHub API calls and insert
        # new data in the proper database table
        for analytic_type in daily_stat_dict:
            if not daily_stat_dict[analytic_type]:
                continue

            for date in daily_stat_dict[analytic_type]:
                if date in dates_in_db_dict[analytic_type]:
                    # go to next date if there is already an entry for the date
                    # for that repo in the database table
                    continue

                analytics_summary = None
                if analytic_type == 'clones':
                    analytics_summary = GithubDailyClonesCount()
                elif analytic_type == 'views':
                    analytics_summary = GithubDailyViewsCount()
                else:
                    print("GitHub analytic type is neither 'clones' nor 'views'")

                if analytics_summary:
                    analytics_summary.date = date
                    analytics_summary.repo = sub_repo
                    analytics_summary.timestamp = daily_stat_dict[analytic_type][date]['timestamp']
                    analytics_summary.count = daily_stat_dict[analytic_type][date]['count']
                    analytics_summary.unique_count = daily_stat_dict[analytic_type][date]['unique_count']

                    db.session.merge(analytics_summary)
                    db.session.commit()


def _get_repo_analytics(app, repo):
    """
    Queries the GitHub API for views and clones traffic information and returns
    a dictionary with the API response information.

    Structure of the returned dictionary:
        {
            "clones": {
                "2022-02-28": {
                    "timestamp": "2022-02-28 00:00:00",
                    "date": "2022-02-28",
                    "count": "5",
                    "unique_count": "1"
                },
                "2022-03-01": {
                    "timestamp": "2022-03-01 00:00:00",
                    "date": "2022-03-01",
                    "count": "6",
                    "unique_count": "2"
                },
                ...
            },
            "views": {
                "2022-02-28": {
                    "timestamp": "2022-02-28 00:00:00",
                    "date": "2022-02-28",
                    "count": "3",
                    "unique_count": "1"
                },
                ...
            }
        }
    """

    from github import Github
    # https://github.com/pygithub/pygithub
    # https://pygithub.readthedocs.io/en/stable/
    # @todo: remove PyGithub dependency. the only place this is used is g.get_repo

    print(f'[INFO   ] Fetching GitHub analytics for {repo}')
    token = app.config['GITHUB_PAT']
    g = Github(token)

    g_analytics = {}
    try:
        github_repo = g.get_repo(repo)

        g_analytics['clones'] = github_repo.get_clones_traffic(per='day')
        g_analytics['views'] = github_repo.get_views_traffic(per='day')
    except Exception as e:
        g_analytics['clones'] = None
        g_analytics['views'] = None
        print(f"Error while fetching GitHub analytics for {repo}:\n\t{e}")

    daily_stat_dict = {
        'clones': {},
        'views': {}
    }
    for analytic_type, traffic_obj in g_analytics.items():
        if traffic_obj:
            for day_data in getattr(traffic_obj, analytic_type):
                timestamp = day_data.timestamp
                date = timestamp.strftime('%Y-%m-%d')
                daily_stat_dict[analytic_type][date] = {
                    "timestamp": timestamp,
                    "date": date,
                    "count": day_data.count,
                    "unique_count": day_data.uniques
                }

    return daily_stat_dict


def _update_research_use(app, dry_run=False):
    from app import research_use as ru
    from app.search.models import DATSDataset

    inputs = []
    for d in DBDataset.query.order_by(DBDataset.id).all():
        try:
            dats = DATSDataset(d.fspath, dataset_id=d.dataset_id)
            inputs.append(ru.dataset_inputs(d.dataset_id, dats.descriptor, dats.evidencePublication))
        except Exception:
            continue   # unreadable record: skipped here as everywhere else
    from app.experiments.dats import DATSExperiment
    for e in DBExperiment.query.order_by(DBExperiment.id).all():
        try:
            inputs.append(ru.experiment_inputs(e.experiment_id, DATSExperiment(e.fspath).descriptor))
        except Exception:
            continue   # unreadable experiment: skipped, as on the Experiments list
    overrides_path = os.path.join(os.getcwd(), 'app/static/datasets/research-use-overrides.json')
    overrides = {}
    if os.path.exists(overrides_path):
        with open(overrides_path) as f:
            overrides = json.load(f)
    data_path = app.config['DATA_PATH']
    fetch = ru.Fetcher(os.path.join(data_path, 'research_use', 'cache'), app.config.get('OPENALEX_API_KEY'))
    if not fetch.key:
        print('OPENALEX_API_KEY is not set: OpenAlex citation and full-text searches are skipped.')
    result = ru.build(inputs, fetch, overrides)
    failed = ru.too_many_failures(fetch)
    if failed:
        print(f'Not saved: too many failed requests to {", ".join(failed)} {dict(fetch.failures)}. '
              'latest.json is unchanged; run again later.')
        raise SystemExit(1)
    if dry_run:
        print(ru.changes(ru.load_latest(data_path), result))
        return
    print(ru.save(data_path, result))
