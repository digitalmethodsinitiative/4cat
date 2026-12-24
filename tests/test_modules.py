import traceback
from traceback import FrameSummary

import pytest
import time
import json
from pathlib import Path
import os
from unittest.mock import patch, MagicMock

"""
In order to ensure imports do not instantiate objects (e.g., `from config_manager import config`),
we import within the test functions and utilize pytest.fixtures to mock the necessary components
(e.g., `config`).
"""

PATH_ROOT = Path(os.path.abspath(os.path.dirname(__file__))).joinpath("..").resolve()
DATASOURCES = PATH_ROOT.joinpath("datasources")

@pytest.fixture
def mock_database():
    """
    Mock the database connection.
    """
    with patch("common.config_manager.Database") as mock_cfg_db, \
         patch("backend.lib.worker.Database") as mock_worker_db:
        mock_database_instance = MagicMock()
        mock_cfg_db.return_value = mock_database_instance
        mock_worker_db.return_value = mock_database_instance
        yield mock_database_instance

@pytest.fixture
def mock_basic_config(tmp_path, mock_database):
    """
    Set up a config reader without connecting it to the database
    """
    class mocked_config:
        pass

    mocked_basic_config = mocked_config()
    mocked_basic_config.get = MagicMock(side_effect=lambda key, default=None, is_json=False, user=None, tags=None: {
            "PATH_ROOT": PATH_ROOT,
            "PATH_DATA": PATH_ROOT,
            "PATH_LOGS": PATH_ROOT / "logs",
            "PATH_EXTENSIONS": PATH_ROOT / "config/extensions",
            "extensions.enabled": {},
        }.get(key, default))
    mocked_basic_config.load_user_settings = MagicMock()
    # Create necessary directories
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    yield mocked_basic_config
       
@pytest.fixture
def logger(mock_basic_config):
    """
    Initialize the Logger and return it.

    This also allows us to use our Logger for testing.
    """
    from common.lib.logger import Logger
    return Logger(logger_name="pytest", output=True, log_path=mock_basic_config.get("PATH_LOGS").joinpath("test.log"), log_level='DEBUG')

def test_logger(logger, mock_basic_config):
    # Initialize the logger
    log = logger

    # Verify that mock_config.get was called
    mock_basic_config.get.assert_any_call("PATH_LOGS")
    
    # Check if the logger is initialized correctly
    assert log is not None
    assert log.logger is not None
    assert log.logger.level == 10  # DEBUG level

    # Test logging a message
    log.info("This is a test log message.")
    
    # Check if the message was logged (you would need to check the log file in a real test)
    log_file_path = mock_basic_config.get("PATH_LOGS") / 'test.log'
    with open(log_file_path, 'r') as f:
        logs = f.read()
        assert "This is a test log message." in logs

@pytest.fixture
def fourcat_modules(mock_basic_config):
    from common.lib.module_loader import ModuleCollector
    # Initialize the ModuleCollector and return it
    return ModuleCollector(config=mock_basic_config)

@pytest.mark.dependency()
def test_module_collector(logger, fourcat_modules):
    if fourcat_modules.log_buffer:
        logger.warning(fourcat_modules.log_buffer)

    # Assert workers
    assert isinstance(fourcat_modules.workers, dict)
    assert len(fourcat_modules.workers) > 0
    logger.info(f"Found {len(fourcat_modules.workers)} workers")

    # Assert processors
    assert isinstance(fourcat_modules.processors, dict)
    assert len(fourcat_modules.processors) > 0
    logger.info(f"Found {len(fourcat_modules.processors)} processors")

    # Assert datasources
    assert isinstance(fourcat_modules.datasources, dict)
    assert len(fourcat_modules.datasources) > 0
    logger.info(f"Found {len(fourcat_modules.datasources)} datasources")

    # Check if any modules could not be loaded
    if fourcat_modules.missing_modules:
        logger.error(f"Unable to import modules: {', '.join(fourcat_modules.missing_modules.keys())}")
    else:
        logger.info("No missing modules")
    if fourcat_modules.failed_modules:
        logger.error(f"Modules with errors: {fourcat_modules.failed_modules}")
    assert len(fourcat_modules.missing_modules) == 0
    assert len(fourcat_modules.failed_modules) == 0


@pytest.fixture
def mock_job():
    with patch("common.lib.job.Job") as mock_job:
        mock_job_instance = MagicMock()
        mock_job_instance.data = {
            "id": "test_job_id",  # Provide a realistic job ID
        }
        mock_job.return_value = mock_job_instance
        yield mock_job_instance

@pytest.fixture
def mock_job_queue():
    # Mock the job queue
    with patch("common.lib.queue.JobQueue") as mock_job_queue:
        mock_job_queue_instance = MagicMock()
        mock_job_queue.return_value = mock_job_queue_instance
        yield mock_job_queue_instance

def test_worker_initialization(mock_database, mock_job, mock_job_queue):
    # Mostly to ensure testing and mocks are working as appropriate, but also check BasicWorker inits
    from backend.lib.worker import BasicWorker

    class TestWorker(BasicWorker):
        def work(self):
            pass

    # Initialize the worker with mocks
    TestWorker(
        logger=MagicMock(),
        job=mock_job,
        queue=mock_job_queue,
        manager=MagicMock(),
        modules=MagicMock()
    )

@pytest.fixture
def mock_dataset_database():
    # Mock the database connection in dataset
    with patch("common.lib.database.Database") as mock_database:
        mock_database_instance = MagicMock()
        # This should be a dataset record
        mock_database_instance.fetchone.return_value = {
            "key": "test_dataset",
            "query": "pytest_test_dataset",
            "parameters": json.dumps({"test": "parameters"}),
            "result_file": "",
            "creator": "test_owner",
            "status": "",
            "type": "test_type",
            "timestamp": int(time.time()),
            "is_finished": False,
            "is_private": False,
            "software_version": "4cat_test",
            "software_source": "pytest",
            "software_file": "",
            "num_rows": 0,
            "progress": 0.0,
            "key_parent": ""
        }
        mock_database.return_value = mock_database_instance
        yield mock_database_instance

@pytest.fixture
def mock_dataset(mock_dataset_database, fourcat_modules):
    from common.lib.dataset import DataSet
    # Patch the refresh_owners method to prevent it from running
    # Patch get_parent to return a mock object; some get_options methods expect it (usually would not run due to is_compatible_with)
    with patch.object(DataSet, "refresh_owners", return_value=None), \
         patch.object(DataSet, "get_parent", return_value=MagicMock(type="test_parent")):
        dataset = DataSet(key="test_dataset", db=mock_dataset_database, modules=fourcat_modules)
        yield dataset


@pytest.fixture
def mock_dataset_with_columns(mock_dataset_database, fourcat_modules):
    """
    A parent dataset that has columns

    Processors routinely build their options differently when the parent has
    columns: a plain text field becomes a list of columns to pick from, and a
    default is chosen out of those columns. get_columns() returns nothing when
    there is no result file to read, as with the mock dataset above, so that
    whole branch of get_options() never runs - and the options it produces go
    unchecked. This parent reports columns so those options are built too.
    """
    from common.lib.dataset import DataSet

    columns = ["id", "thread_id", "timestamp", "body", "subject", "author", "image_url", "video_hash"]
    with patch.object(DataSet, "refresh_owners", return_value=None), \
         patch.object(DataSet, "get_parent", return_value=MagicMock(type="test_parent")):
        dataset = DataSet(key="test_dataset", db=mock_dataset_database, modules=fourcat_modules)
        # give the columns to this dataset only, rather than to every DataSet:
        # the column-less parent is used in the same test and has to keep
        # reporting none, or both parents would be the same thing
        dataset.get_columns = lambda annotation_columns=True: columns
        yield dataset


@pytest.mark.dependency(depends=["test_module_collector"])
def test_processors(logger, fourcat_modules, mock_job, mock_job_queue, mock_dataset, mock_database, mock_basic_config):
    """
    Test all processors separately ensuring they are valid and can be instantiated and report all failures at the end.
    """
    from backend.lib.processor import BasicProcessor

    failures = []  # Collect failures for reporting

    # Iterate over all processors in fourcat_modules
    for processor_name, processor_class in fourcat_modules.processors.items():
        logger.info(f"Testing processor: {processor_name}")

        try:
            # Check if the processor is a subclass of BasicProcessor
            assert issubclass(processor_class, BasicProcessor), f"{processor_name} is not a subclass of BasicProcessor"

            # Check if required attributes are implemented
            required_attributes = ["type", "category", "title", "description", "extension"]
            for attr in required_attributes:
                assert hasattr(processor_class, attr), f"{processor_name} is missing required attribute: {attr}"
                assert getattr(processor_class, attr), f"{processor_name} has an empty value for attribute: {attr}"

            # Check if required methods are implemented
            required_methods = ["get_options", "process"]
            for method in required_methods:
                assert hasattr(processor_class, method), f"{processor_name} is missing required method: {method}"
                assert callable(getattr(processor_class, method)), f"{processor_name} has a non-callable method: {method}"

            # Test get_options with mock_dataset
            try:
                processor_class.get_options(parent_dataset=mock_dataset, config=mock_basic_config)
            except Exception as e:
                # Log the failure and add it to the failures list
                trace = get_trace(traceback.TracebackException.from_exception(e).stack)
                logger.error(f"Processor {processor_name} failed in get_options: {e} (in {trace.filename.split('/')[-1]}:{trace.lineno})")
                failures.append((processor_name, str(e)))

            # Check if processor Class has "options" attribute
            if hasattr(processor_class, "options"):
                logger.error(f"{processor_name} has deprecated 'options' attribute; use get_options() method instead.")
                failures.append((processor_name, "'options' attribute is deprecated"))

            # Check if the processor can be instantiated
            try:
                processor_class(logger, job=mock_job, queue=mock_job_queue, manager=None, modules=fourcat_modules)
            except Exception as e:
                trace = get_trace(traceback.TracebackException.from_exception(e).stack)
                logger.error(f"Processor {processor_name} failed in process(): {e} (in {trace.filename.split('/')[-1]}:{trace.lineno})")
                failures.append((processor_name, str(e)))

        except Exception as e:
            trace = get_trace(traceback.TracebackException.from_exception(e).stack)
            logger.error(f"Processor {processor_name} failed while setting up: {e} (in {trace.filename.split('/')[-1]}:{trace.lineno})")
            failures.append((processor_name, str(e)))


    # Report all failures at the end
    if failures:
        names = [name for name, _ in failures]
        failure_messages = "\n".join([f"{name}: {error}" for name, error in failures])
        pytest.fail(f"The following processors failed: {names}\n{failure_messages}")
    else:
        logger.info("All processors passed successfully.")


@pytest.mark.dependency(depends=["test_module_collector"])
def test_option_default_validity(logger, fourcat_modules, mock_job, mock_job_queue, mock_dataset,
                                 mock_dataset_with_columns, mock_database, mock_basic_config):
    """
    Every option's declared default must be valid under that option's own
    rules. A bad default -- a number outside its own min/max, a coerce_type
    that is not a callable type, a multi-value default that is not a list,
    unparseable JSON -- is a mistake in the option definition, not user input,
    and should never reach a user. Catch those here instead.

    Options are checked for a parent dataset with and without columns, because
    a processor commonly offers different options for each: without columns a
    field may be plain text, and with them the same field becomes a list of
    columns to choose from, with a default picked out of those columns. Only
    checking one of the two leaves the other's options unchecked.

    Uses UserInput.validate_default. Membership of choice/multi defaults in
    option lists that are built from the parent dataset at runtime is
    intentionally not checked (it cannot be verified out of context).
    """
    from common.lib.user_input import UserInput

    problems = []
    for parent_description, parent in (("no columns", mock_dataset),
                                       ("with columns", mock_dataset_with_columns)):
        for processor_name, processor_class in fourcat_modules.processors.items():
            try:
                options = processor_class.get_options(parent_dataset=parent, config=mock_basic_config)
            except Exception:
                # a failing get_options is test_processors' concern, not this test's
                continue

            if not isinstance(options, dict):
                continue

            for option_name, settings in options.items():
                if not isinstance(settings, dict):
                    continue
                problem = UserInput.validate_default(settings)
                if problem:
                    logger.error(f"{processor_name} option '{option_name}' (parent {parent_description}): {problem}")
                    problems.append(f"{processor_name}.{option_name} (parent {parent_description}): {problem}")

    if problems:
        pytest.fail("The following option defaults are invalid:\n" + "\n".join(problems))
    else:
        logger.info("All option defaults are valid.")


@pytest.mark.dependency(depends=["test_module_collector"])
def test_option_keys_known(logger, fourcat_modules, mock_job, mock_job_queue, mock_dataset,
                           mock_dataset_with_columns, mock_database, mock_basic_config):
    """
    Every key in an option's settings dictionary must be one the framework
    understands. An unknown key (e.g. 'coerce' instead of 'coerce_type') is
    silently ignored at parse time, so the setting it was meant to express
    quietly has no effect. Catch those typos here.

    Checked for a parent dataset with and without columns, since a processor
    may offer different options for each (see test_option_default_validity).

    See UserInput.KNOWN_OPTION_KEYS for the recognised set.
    """
    from common.lib.user_input import UserInput

    problems = []
    for parent_description, parent in (("no columns", mock_dataset),
                                       ("with columns", mock_dataset_with_columns)):
        for processor_name, processor_class in fourcat_modules.processors.items():
            try:
                options = processor_class.get_options(parent_dataset=parent, config=mock_basic_config)
            except Exception:
                continue

            if not isinstance(options, dict):
                continue

            for option_name, settings in options.items():
                unknown = UserInput.unknown_option_keys(settings)
                if unknown:
                    logger.error(f"{processor_name} option '{option_name}' (parent {parent_description}): "
                                 f"unknown key(s) {unknown}")
                    problems.append(f"{processor_name}.{option_name} (parent {parent_description}): "
                                    f"unknown key(s) {', '.join(unknown)}")

    if problems:
        pytest.fail("The following options have unrecognised keys:\n" + "\n".join(problems))
    else:
        logger.info("All option keys are recognised.")


def test_parse_all_warns_about_a_bad_default_but_does_not_correct_it():
    """
    An option's default is set by us, so an invalid one is our bug and
    developers are warned about it. It is deliberately not corrected quietly:
    the form pre-fills defaults, so silently replacing the value would run the
    analysis on something the user never chose and cannot see, which is worse
    than an error. It is reported like any other invalid value instead.
    """
    from common.lib.user_input import UserInput
    from common.lib.exceptions import QueryParametersException

    options = {"threshold": {
        "type": UserInput.OPTION_TEXT,
        "help": "Threshold",
        "coerce_type": float,
        "default": 27.0,  # invalid: above the max below
        "min": 0,
        "max": 5,
    }}
    log = MagicMock()

    # the form pre-fills the (bad) default and submits it back
    with pytest.raises(QueryParametersException):
        UserInput.parse_all(options, {"option-threshold": "27.0"}, silently_correct=False, log=log)

    assert log.warning.called, "developers should be warned about the bad default"


def test_parse_all_error_names_the_option():
    """
    A genuine user error should say which option it is about, rather than a
    bare 'Provide a value of 5 or lower.' with no context.
    """
    from common.lib.user_input import UserInput
    from common.lib.exceptions import QueryParametersException

    options = {"cd_threshold": {
        "type": UserInput.OPTION_TEXT,
        "help": "Pixel intensity delta threshold",
        "coerce_type": float,
        "default": 1.0,  # valid, so the value below is the user's own doing
        "min": 0,
        "max": 5,
    }}

    with pytest.raises(QueryParametersException) as raised:
        UserInput.parse_all(options, {"option-cd_threshold": "99"}, silently_correct=False)

    assert "Pixel intensity delta threshold" in str(raised.value)


@pytest.mark.dependency(depends=["test_module_collector"])
def test_compatibility_coverage(logger, fourcat_modules):
    """
    Every concrete, non-collector processor should express its input contract.
    Three states, differentiated:

    * declares a `compatibility` (a Compatibility instance) -- fully covered;
    * keeps an `is_compatible_with` override but NO coarse Compatibility --
      "covered" for runtime, but *opaque to the processor map*: it can't place the
      processor without at least a coarse spec. Surfaced as a warning, not a
      failure;
    * neither -- a hard failure: it silently rides the BasicProcessor default,
      which is almost never intended.

    Collectors (datasources) consume uploads/queries, not an existing dataset, so
    they have no consumer-side compatibility and are exempt. Abstract bases that
    genuinely run on nothing use the `Compatibility(types=set())` convention,
    which counts as declared.
    """
    from backend.lib.processor import BasicProcessor
    from backend.lib.search import Search
    from common.lib.compatibility import Compatibility

    base_method = BasicProcessor.is_compatible_with.__func__
    stragglers = []       # neither a Compatibility nor an override -- hard failure
    override_only = []    # an override but no coarse Compatibility -- opaque to the map

    for name, processor_class in fourcat_modules.processors.items():
        # collectors run on no dataset (a Search subclass, or a -search/-import type)
        if issubclass(processor_class, Search) or name.endswith(("-search", "-import")):
            continue

        if isinstance(getattr(processor_class, "compatibility", None), Compatibility):
            continue  # fully covered

        # detect an override however it is declared: a classmethod or bound
        # method exposes the underlying function as __func__, while a staticmethod
        # or plain method already IS that function, so fall back to the attribute
        # itself. (Without this fallback a @staticmethod override reads as no
        # override and is misreported as a hard-failing straggler.)
        attr = processor_class.is_compatible_with
        own_method = getattr(attr, "__func__", attr)
        if own_method is not base_method:
            override_only.append(name)
        else:
            stragglers.append(name)

    # surfaced, not failed: an override with no coarse Compatibility is opaque to
    # the map -- it has no spec to read, so it can't place the processor at all
    if override_only:
        logger.warning(
            f"{len(override_only)} processor(s) keep an is_compatible_with override but declare no "
            f"coarse Compatibility (opaque to the map; a coarse spec would help): {sorted(override_only)}"
        )

    if stragglers:
        logger.error(f"{len(stragglers)} processor(s) have neither a Compatibility nor an override: {sorted(stragglers)}")
        pytest.fail(
            "These processors declare no Compatibility and keep no is_compatible_with override "
            f"(they silently ride the BasicProcessor default): {sorted(stragglers)}"
        )

    logger.info(
        f"Compatibility coverage OK ({len(fourcat_modules.processors)} processors; "
        f"{len(override_only)} override-only, 0 stragglers)."
    )


@pytest.mark.dependency(depends=["test_module_collector"])
def test_required_settings_keys_declared(logger, fourcat_modules):
    """
    Every `required_settings` key in a Compatibility spec must be a real,
    declarable config setting. A typo'd key fails *safe but silent*:
    config.get("typo") returns None, the requirement is unmet, and the processor
    quietly disappears from the UI with no error. test_compatibility_coverage
    checks that a spec exists; this checks that its setting keys are valid.

    The valid-key universe is built statically from what is actually loaded --
    core config_definition plus the settings modules actually get to register.
    So it needs no populated database, and uninstalled extensions (never loaded
    here) are naturally out of scope rather than false failures.

    Note this asks the collector rather than reading each worker's `config` dict
    directly. A declaration the collector refuses -- one that collides with a
    core setting, or uses a name reserved for core -- stays in the worker's own
    dict but never becomes a setting. Counting those as declarable would let a
    module require a setting it can never have, which is the same safe-but-silent
    failure this test exists to catch.
    """
    from common.lib.compatibility import Compatibility
    from common.lib.config_definition import config_definition

    # core settings + the settings modules successfully declared
    declarable = set(config_definition) | set(fourcat_modules.collect_module_config())

    unknown = []
    for name, processor_class in fourcat_modules.processors.items():
        compatibility = getattr(processor_class, "compatibility", None)
        if not isinstance(compatibility, Compatibility):
            continue
        for requirement in compatibility.required_settings:
            # a requirement is either a bare key or a (key, expected) pair
            key = requirement if isinstance(requirement, str) else requirement[0]
            if key not in declarable:
                unknown.append((name, key))

    if unknown:
        logger.error(f"{len(unknown)} required_settings key(s) are not declared anywhere: {sorted(unknown)}")
    assert not unknown, (
        "These required_settings keys are declared by no loaded module, so the setting is always "
        "None and the processor is silently never compatible (likely a typo or a missing config "
        f"declaration): {sorted(unknown)}"
    )


@pytest.mark.dependency(depends=["test_module_collector"])
def test_datasources(logger, fourcat_modules, mock_job, mock_job_queue, mock_dataset, mock_database):
    from backend.lib.search import Search

    failures = []  # Collect failures for reporting

    # Iterate over all processors in fourcat_modules
    for processor_name, processor_class in fourcat_modules.processors.items():
        try:
            # Identify Search processors and ensure they were named correctly
            if issubclass(processor_class, Search):
                assert (processor_name.replace("-search", "") in fourcat_modules.datasources or processor_name.replace("-import", "") in fourcat_modules.datasources), f"Search worker type {processor_name} is does not appear to be paired with a datasource; please check the naming convention (e.g., {processor_name}-search or {processor_name}-import)."

        except Exception as e:
            # Log the failure and add it to the failures list
            logger.error(f"Datasource {processor_name} failed: {e}")
            failures.append((processor_name, str(e)))

    for datasource_name, datasource_data in fourcat_modules.datasources.items():
        if datasource_name in ["twitter"]:
            # Skip datasources that are not meant to be tested
            # datasource_name is the same as type minus the "-search" (or in error cases "-import") suffix
            # this includes bug https://github.com/digitalmethodsinitiative/4cat/issues/493 which likely needs migrate script fix
            continue
        try:
            assert datasource_data.get("has_worker", False), f"Datasource {datasource_name} does not have a worker"
          
        except Exception as e:
            # Log the failure and add it to the failures list
            logger.error(f"Datasource {datasource_name} failed: {e}")
            failures.append((datasource_name, str(e)))
    
    # Report all failures at the end
    if failures:
        names = [name for name, _ in failures]
        failure_messages = "\n".join([f"{name}: {error}" for name, error in failures])
        pytest.fail(f"The following datasources failed: {names}\n{failure_messages}")
    else:
        logger.info("All datasources passed successfully.")


@pytest.mark.dependency(depends=["test_module_collector"])
def test_validate_query_declarations(logger, fourcat_modules):
    """
    validate_query is always called on the class, never on an instance, so
    any worker that defines its own must make it a @staticmethod, or a
    @classmethod if it needs something from the class. A plain method happens
    to work when called on the class, but binds the query dictionary to `self`
    as soon as it is called on an instance, so enforce the decorator here.
    """
    import inspect
    from backend.lib.processor import BasicProcessor

    offenders = []
    for name, worker in fourcat_modules.processors.items():
        if worker.validate_query is BasicProcessor.validate_query:
            # inherits the store-as-is default; nothing declared to check
            continue

        declaration = inspect.getattr_static(worker, "validate_query")
        if not isinstance(declaration, (staticmethod, classmethod)):
            offenders.append(name)

    assert not offenders, (
        "These workers define validate_query without @staticmethod or @classmethod; it is called "
        f"on the class, so it must be one of these: {sorted(set(offenders))}"
    )


@pytest.mark.dependency(depends=["test_module_collector"])
def test_option_declarations(logger, fourcat_modules, mock_dataset, mock_basic_config):
    """
    Option defaults are stored and filled in exactly as declared - they skip
    the type parsing that user input gets - so a wrongly typed default shows
    up as a confusing runtime value instead of an error. Check the
    declarations themselves: toggles need a True/False default, a choice
    default must be one of the choices, text options with a min/max are
    treated as numbers so their default must be a number, and multi-choice
    defaults must be lists.
    """
    from common.lib.helpers import UserInput

    problems = []
    for name, worker in fourcat_modules.processors.items():
        try:
            options = worker.get_options(parent_dataset=mock_dataset, config=mock_basic_config)
        except Exception:
            # get_options failures are already reported by test_processors
            continue

        for option, settings in (options or {}).items():
            if not isinstance(settings, dict):
                problems.append((name, option, "option settings are not a dictionary"))
                continue

            option_type = settings.get("type")
            default = settings.get("default")

            if option_type in (UserInput.OPTION_TOGGLE, UserInput.OPTION_ANNOTATION):
                if "default" in settings and not isinstance(default, bool):
                    problems.append((name, option, f"toggle default should be True or False, not {default!r}"))

            elif option_type == UserInput.OPTION_CHOICE:
                choices = settings.get("options", {})
                if isinstance(choices, dict) and choices and all(isinstance(choice, dict) for choice in choices.values()):
                    # choices grouped into categories: the real values are the inner keys
                    choices = [value for group in choices.values() for value in group]
                if "default" in settings and choices and default not in choices:
                    problems.append((name, option, f"default {default!r} is not one of the choices"))

            elif option_type in (UserInput.OPTION_TEXT, UserInput.OPTION_TEXT_LARGE, UserInput.OPTION_HUE):
                if ("min" in settings or "max" in settings) and "default" in settings \
                        and not isinstance(default, (int, float)):
                    problems.append((name, option, f"option has a min/max so its value is treated as a number, but the default is {default!r}"))

            elif option_type in (UserInput.OPTION_MULTI, UserInput.OPTION_MULTI_SELECT):
                if "default" in settings and default is not None and not isinstance(default, (list, tuple)):
                    problems.append((name, option, f"default for a multiple-choice option should be a list, not {default!r}"))

    if problems:
        report = "\n".join(f"{name} / {option}: {problem}" for name, option, problem in sorted(problems))
        pytest.fail(f"{len(problems)} option declaration(s) have defaults that do not match their type:\n{report}")
    else:
        logger.info("All option declarations look consistent.")


def test_parse_all_gated_options():
    """
    Options with a "requires" condition are only part of the parsed input when
    their condition is met - whether or not the (hidden) form field was
    submitted. This keeps the stored parameters honest: a missing key means
    the user never saw the option, a present key means they chose a value or
    its default applies. At run time, self.parameters fills every declared
    option regardless (so plain reads are always safe); the stored honesty is
    exposed to workers through BasicProcessor.option_given().
    """
    from common.lib.user_input import UserInput

    options = {
        "gate": {"type": UserInput.OPTION_TOGGLE, "default": False},
        "gated": {"type": UserInput.OPTION_TEXT, "default": ",", "requires": "gate==true"},
        "gated_toggle": {"type": UserInput.OPTION_TOGGLE, "default": True, "requires": "gate==true"},
        "plain": {"type": UserInput.OPTION_TEXT, "default": "x"},
    }

    # gate off, gated fields not submitted: gated options are absent, not defaulted
    parsed = UserInput.parse_all(options, {"option-plain": "y"})
    assert parsed == {"gate": False, "plain": "y"}

    # gate off, gated field submitted anyway (e.g. hidden field still posts):
    # still absent. (plain must be submitted: a missing non-gated option is an
    # incomplete submission and raises)
    parsed = UserInput.parse_all(options, {"option-plain": "y", "option-gated": ";"})
    assert "gated" not in parsed and "gated_toggle" not in parsed

    # gate on: the gated text field is parsed; the gated toggle is absent from
    # the submission, which for a toggle simply means unchecked
    parsed = UserInput.parse_all(options, {"option-gate": "on", "option-plain": "y", "option-gated": ";"})
    assert parsed["gated"] == ";" and parsed["gated_toggle"] is False and parsed["gate"] is True


def test_get_validated_query_flags_stored_none():
    """
    get_validated_query is the doorway between validate_query and the stored
    dataset parameters. It warns when a validate_query stores None for an
    option that was not part of the submission (the query.get() mistake in a
    rebuilt dictionary), and refuses a validate_query that returns nothing.
    """
    from backend.lib.processor import BasicProcessor
    from common.lib.exceptions import ProcessorException

    class Rebuilder(BasicProcessor):
        type = "rebuilder-test"

        def process(self):
            pass

        @staticmethod
        def validate_query(query, request, config):
            return {"kept": query.get("kept"), "junk": query.get("junk")}

    log = MagicMock()
    result = Rebuilder.get_validated_query({"kept": "value"}, None, None, log=log)
    assert result == {"kept": "value", "junk": None}
    log.warning.assert_called_once()
    assert "junk" in log.warning.call_args[0][0]

    log = MagicMock()
    Rebuilder.get_validated_query({"kept": "value", "junk": "given"}, None, None, log=log)
    log.warning.assert_not_called()

    # framework-injected transient keys are stripped from the stored result,
    # even when validate_query returns them (e.g. a modify-in-place worker)
    class PassThrough(BasicProcessor):
        type = "passthrough-test"

        def process(self):
            pass

        @staticmethod
        def validate_query(query, request, config):
            return query

    result = PassThrough.get_validated_query({"kept": "value", "frontend-confirm": True}, None, None)
    assert result == {"kept": "value"}

    class Forgetful(BasicProcessor):
        type = "forgetful-test"

        def process(self):
            pass

        @staticmethod
        def validate_query(query, request, config):
            pass

    with pytest.raises(ProcessorException):
        Forgetful.get_validated_query({}, None, None)


def test_warn_unexpected_parameters():
    """
    Programmatically-queued datasets (preset pipelines, `next` chains) are not
    validated like user queries, so a parameter meant for another processor or
    misspelled is silently ignored. warn_unexpected_parameters logs a warning
    for any key the target processor doesn't declare, while treating framework
    keys and `_`-prefixed internal plumbing as expected. It never raises.
    """
    from backend.lib.processor import BasicProcessor

    def config_with_dev_mode(enabled):
        cfg = MagicMock()
        cfg.get = MagicMock(side_effect=lambda key, default=None, **kw: enabled if key == "dev.mode" else default)
        return cfg

    dev_on = config_with_dev_mode(True)

    processor = MagicMock()
    processor.type = "tokenise-posts"
    processor.get_options.return_value = {"docs_per": {}, "columns": {}}

    # a key the processor doesn't declare is flagged; declared, framework, and
    # underscore-prefixed keys are not
    log = MagicMock()
    BasicProcessor.warn_unexpected_parameters(
        processor,
        {"docs_per": "month", "columns": "body", "timeframe": "x",
         "next": [], "attach_to": "k", "_internal": 1},
        parent_dataset=None, config=dev_on, log=log)
    log.warning.assert_called_once()
    assert "timeframe" in log.warning.call_args[0][0]

    # nothing unexpected -> no warning
    log = MagicMock()
    BasicProcessor.warn_unexpected_parameters(
        processor, {"docs_per": "month"}, parent_dataset=None, config=dev_on, log=log)
    log.warning.assert_not_called()

    # a key the target reads but does not declare, listed in accepted_parameters,
    # is not flagged (e.g. a config-gated option a preset deliberately passes)
    processor.accepted_parameters = ("also_indirect",)
    log = MagicMock()
    BasicProcessor.warn_unexpected_parameters(
        processor, {"docs_per": "month", "also_indirect": "all"},
        parent_dataset=None, config=dev_on, log=log)
    log.warning.assert_not_called()

    # dev mode off -> no warning, even for an unexpected key
    log = MagicMock()
    BasicProcessor.warn_unexpected_parameters(
        processor, {"timeframe": "x"}, parent_dataset=None, config=config_with_dev_mode(False), log=log)
    log.warning.assert_not_called()

    # a processor whose get_options raises must not raise here
    broken = MagicMock()
    broken.type = "broken"
    broken.get_options.side_effect = RuntimeError("boom")
    log = MagicMock()
    BasicProcessor.warn_unexpected_parameters(
        broken, {"anything": 1}, parent_dataset=None, config=dev_on, log=log)
    log.warning.assert_not_called()


def test_remove_sensitive_parameters_from_next(mock_dataset):
    """
    Sensitive values queued for follow-up processors in a dataset's `next`
    chain (e.g. an API key a follow-up needs) must be removed from the stored
    record once the follow-up datasets exist and hold their own copy. Nested
    chains are cleaned recursively; non-sensitive values are left in place.
    """
    fake_processor = MagicMock()
    fake_processor.get_options.return_value = {
        "api_key": {"sensitive": True},
        "amount": {},
    }
    mock_dataset.modules = MagicMock()
    mock_dataset.modules.processors = {"fake-proc": fake_processor}

    mock_dataset.parameters = {
        "next": [{
            "type": "fake-proc",
            "parameters": {
                "api_key": "SECRET",
                "amount": 5,
                "next": [{
                    "type": "fake-proc",
                    "parameters": {"api_key": "ALSO_SECRET", "amount": 9},
                }],
            },
        }],
    }

    mock_dataset.remove_sensitive_parameters_from_next(config=None)

    top = mock_dataset.parameters["next"][0]["parameters"]
    assert "api_key" not in top, "top-level sensitive key should be removed"
    assert top["amount"] == 5, "non-sensitive key should be kept"
    nested = top["next"][0]["parameters"]
    assert "api_key" not in nested, "nested sensitive key should be removed"
    assert nested["amount"] == 9, "nested non-sensitive key should be kept"


def test_remove_sensitive_parameters(mock_dataset):
    """
    Sensitive option values (e.g. API keys) must be removed from a dataset's
    own stored parameters as soon as it runs. The options are resolved from
    both the processor that produced the dataset and the one matching its
    current type (these can differ once a filter has adopted a new type), so a
    sensitive option declared by either is scrubbed while non-sensitive values
    are left in place.
    """
    producer = MagicMock()
    producer.get_options.return_value = {"api_key": {"sensitive": True}, "amount": {}}
    own = MagicMock()
    own.get_options.return_value = {"session_token": {"sensitive": True}}

    mock_dataset.get_producer_processor = MagicMock(return_value=producer)
    mock_dataset.get_own_processor = MagicMock(return_value=own)

    deleted = []
    mock_dataset.delete_parameter = MagicMock(side_effect=deleted.append)

    mock_dataset.remove_sensitive_parameters(config=None)

    # a sensitive option declared by either processor is removed; the
    # non-sensitive one is left untouched
    assert set(deleted) == {"api_key", "session_token"}
    assert "amount" not in deleted


def test_retry_of_finished_dataset_cleans_next(monkeypatch):
    """
    If a worker crashes after finishing its dataset, the retry should still
    remove sensitive values from the `next` chain before closing the job.
    """
    from backend.lib import processor

    class Finished(processor.BasicProcessor):
        type = "finished-test"

        def process(self):
            raise AssertionError("a finished dataset should not be processed again")

    dataset = MagicMock()
    dataset.data = {}
    dataset.parameters = {}
    dataset.is_finished.return_value = True
    for name in ("DataSet", "User", "ConfigWrapper", "get_software_commit"):
        monkeypatch.setattr(processor, name, MagicMock(return_value=dataset if name == "DataSet" else MagicMock()))

    worker = Finished.__new__(Finished)
    worker.log, worker.db, worker.modules, worker.config, worker.job = (MagicMock() for _ in range(5))
    worker.interrupted = False
    worker.source_dataset = None

    worker.work()

    dataset.remove_sensitive_parameters_from_next.assert_called_once()
    worker.job.finish.assert_called_once()


def test_search_does_not_log_credentials():
    """
    Search workers log the parameters they run with. That log line should not
    contain credentials: not the values of sensitive options, not Telegram's
    `api_` options, and not the API keys of queued follow-up processors.
    """
    from backend.lib.search import Search

    class LoggingSearch(Search):
        type = "logging-test-search"

        @classmethod
        def get_options(cls, parent_dataset=None, config=None):
            return {"query": {}, "password": {"sensitive": True}, "api_hash": {}}

        def get_items(self, query):
            return None

    worker = LoggingSearch.__new__(LoggingSearch)
    worker.log = MagicMock()
    worker.config = MagicMock()
    worker.dataset = MagicMock()
    worker.parameters = {
        "query": "visible",
        "password": "SECRET",
        "api_hash": "SECRET",
        "next": [{"type": "audio-to-text", "parameters": {"api_key": "SECRET"}}],
    }

    worker.process()

    logged = worker.log.info.call_args[0][0]
    assert "visible" in logged
    assert "SECRET" not in logged
    # the worker itself still needs these values
    assert worker.parameters["password"] == "SECRET" and worker.parameters["next"]


def test_dataset_finish_raises_on_double_finish(mock_dataset):
    """
    Regression guard for common/lib/dataset.py:986.

    A second finish() call on an already-finished dataset would silently
    overwrite status_type (e.g. downgrade WARNING → SUCCESS), since finish()
    writes status_type directly via db.update and is not protected by the
    no_status_updates flag that guards update_status. The raise turns that
    silent corruption into a loud failure. If this test starts failing
    because finish() was made idempotent, that change re-introduces the
    bug class fixed in processors/metrics/url_titles.py.
    """
    from common.lib.dataset import StatusType

    mock_dataset.data["is_finished"] = True
    mock_dataset.data["status_type"] = StatusType.WARNING.value

    with pytest.raises(RuntimeError, match="finished"):
        mock_dataset.finish(5)

def test_every_core_data_source_folder_registers():
    """
    A folder under datasources/ that holds Python code must register as a data
    source. 4CAT's own data sources always win a DATASOURCE clash, so a core
    folder left half-removed is worse than no folder at all: it keeps the id an
    extension is trying to take over, and the extension is refused in favour of
    something that no longer works. Retiring a data source to an extension means
    removing 4CAT's copy, not emptying it.

    A folder with no Python code in it is not checked. Deleting the files leaves
    the directory behind on an existing checkout (git does not track directories,
    and __pycache__ is ignored), and that leftover is litter rather than a
    half-removed data source - the collector never looks at it.
    """
    offenders = {}
    for folder in sorted(DATASOURCES.glob("*/")):
        if not folder.is_dir() or not any(folder.rglob("*.py")):
            continue

        init = folder.joinpath("__init__.py")
        source = init.read_text(encoding="utf-8") if init.exists() else ""
        missing = [name for name in ("DATASOURCE", "init_datasource") if name not in source]
        if missing:
            offenders[folder.name] = missing

    assert not offenders, (
        f"these datasources/ folders contain Python code but do not register as a data source, so 4CAT "
        f"holds their id without providing anything: {offenders}. Remove the folder, or give it an "
        f"__init__.py defining both names."
    )


def test_a_second_collector_reports_no_data_source_clashes(fourcat_modules, mock_basic_config):
    """
    4CAT refuses a DATASOURCE id an earlier folder already provided, so an
    extension cannot take over a built-in data source.

    The registry that check reads is shared by every collector in the process,
    and load_datasources() always rescans, so without comparing folders a second
    collector reports every data source already loaded as a clash - telling the
    operator to rename a built-in, naming the same folder on both sides. This
    fixture is function-scoped and several tests ask for it, so more than one
    collector per run is the normal case, not a corner one.
    """
    from common.lib.module_loader import ModuleCollector

    second = ModuleCollector(config=mock_basic_config)

    clashes = [line for line in second.log_buffer.split("\n") if "already provided by" in line]
    assert not clashes, f"rescanning a folder that is already registered is not a clash: {clashes}"


def test_two_folders_claiming_one_data_source_id_are_reported(mock_basic_config):
    """
    A real clash - two different folders declaring the same DATASOURCE - still
    has to be reported, and whichever was registered first is kept.
    """
    from common.lib.module_loader import ModuleCollector

    collector = object.__new__(ModuleCollector)
    collector.log_buffer = ""
    collector.config = mock_basic_config
    # set on the instance, so the registry shared by the class is left alone
    collector.datasources = {"bsky": {"path": Path("/somewhere/else"), "name": "Not really Bluesky"}}

    collector.load_datasources()

    assert "already provided by" in collector.log_buffer
    assert collector.datasources["bsky"]["path"] == Path("/somewhere/else"),         "the folder registered first keeps the id"


def get_trace(stack) -> FrameSummary:
    """
    Get relevant stack trace frame

    Skips over frames that are from (frozen) internal libraries

    :param stack:
    :return FrameSummary:
    """
    bit = stack.pop()
    while stack and not bit.filename.startswith(str(PATH_ROOT)):
        bit = stack.pop()

    return bit