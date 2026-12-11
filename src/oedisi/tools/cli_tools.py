"""CLI tools for building and running OEDISI simulations."""

from typing import Any
from pathlib import Path
from uuid import uuid4
import subprocess
import yaml
import json
import os

from kubernetes import client
import click

from oedisi.componentframework.basic_component import (
    basic_component,
    ComponentDescription,
)

from oedisi.componentframework.mock_component import MockComponent
from oedisi.componentframework.system_configuration import (
    RunnerConfig,
    generate_runner_config,
    WiringDiagram,
    Component,
)


from .pausing_broker import PausingBroker
from .runner import background_simulation, run_simulation
from .testing_broker import TestingBroker
from .metrics import evaluate_estimate

from oedisi.types.common import (
    APP_NAME,
    BASE_DOCKER_IMAGE,
    BROKER_SERVICE,
    DOCKER_HUB_USER,
    KUBERNETES_SERVICE_PREFIX,
)
from oedisi.types.helics_config import SharedFederateConfig, HELICSBrokerConfig


@click.group()
def cli():
    """OEDISI CLI for building and running simulations."""
    pass


def _bad_type_checker(type, x):
    """Return True for all types (no type checking)."""
    return True


def _get_basic_component(filename):
    """Load basic component from component definition file while setting directory.

    Returns
    -------
    BasicComponent class with directory at the filename with no type checking
    """
    # before, the runner would use the directory given _in_ the component description
    # which may be inaccurate
    with open(filename) as f:
        comp_desc = ComponentDescription.model_validate(json.load(f))
    comp_desc.directory = os.path.dirname(filename)
    return basic_component(comp_desc, _bad_type_checker)


@cli.command()
@click.option(
    "--target-directory",
    default="build",
    type=click.Path(),
    help="Target directory to put the system in",
)
@click.option(
    "--system",
    default="system.json",
    type=click.Path(),
    help="Wiring diagram json to build",
)
@click.option(
    "--component-dict",
    default="components.json",
    type=click.Path(),
    help="path to JSON Dictionary of component folders",
)
@click.option(
    "-m",
    "--multi-container",
    is_flag=True,
    default=False,
    show_default=True,
    help="Use the flag to create docker-compose config files for a "
    "multi-container implementation.",
)
@click.option(
    "-p",
    "--broker-port",
    default=8766,
    show_default=True,
    help="REST API broker port for multi-container deployments.",
)
@click.option(
    "--helics-port",
    type=int,
    help="HELICS broker port for local builds (overrides system.json)",
)
@click.option(
    "--helics-core-type",
    type=click.Choice(["zmq", "tcp", "udp", "ipc", "inproc"], case_sensitive=False),
    help="HELICS core type for local builds (overrides system.json)",
)
@click.option(
    "--helics-broker-key",
    help="HELICS broker authentication key for local builds (overrides system.json)",
)
@click.option(
    "-i",
    "--simulation-id",
    help="Simulation ID for kubernetres or docker compose configurations.",
)
def build(
    target_directory,
    system,
    component_dict,
    multi_container,
    broker_port,
    helics_port,
    helics_core_type,
    helics_broker_key,
    simulation_id,
):
    r"""Build to the simulation folder.

    Examples::

        oedisi build

        oedisi build --component-dict components.json --system scenario.json

    \f

    Parameters
    ----------
    target_directory : str (default="build")
        build path
    system : str (default="system.json")
        path to wiring diagram json
    component_dict : str (default="components.json")
        path to JSON dictionary of component folders
    multi_container: bool
        A boolean specifying whether or not we're using the multi-container approach
    broker_port: float
        The port of the broker. If using kubernetes, is internal to k8s
    """
    click.echo(f"Loading the components defined in {component_dict}")
    with open(component_dict) as f:
        component_dict_of_files = json.load(f)
        component_types = {
            name: _get_basic_component(component_file)
            for name, component_file in component_dict_of_files.items()
        }

    click.echo(f"Loading system json {system}")
    with open(system) as f:
        wiring_diagram = WiringDiagram.model_validate(json.load(f))

    if helics_port or helics_core_type or helics_broker_key:
        if multi_container:
            raise click.UsageError(
                "HELICS broker options (--helics-port, --helics-core-type, "
                "--helics-broker-key) are not supported for multi-container builds. "
                "Use -p/--broker-port for the REST API port."
            )

        shared_config = wiring_diagram.shared_helics_config or SharedFederateConfig()
        broker_config = shared_config.broker or HELICSBrokerConfig()

        if helics_core_type:
            shared_config.core_type = helics_core_type
        if helics_port:
            broker_config.port = helics_port
        if helics_broker_key:
            broker_config.key = helics_broker_key

        if helics_port or helics_broker_key:
            shared_config.broker = broker_config

        wiring_diagram.shared_helics_config = shared_config

    click.echo(f"Building system in {target_directory}")

    if multi_container:
        # Validate no broker overrides in multicontainer mode
        if wiring_diagram.shared_helics_config is not None:
            raise click.UsageError(
                "Multicontainer builds do not support 'shared_helics_config'. "
                "Broker configuration is controlled by the broker service at runtime."
            )

        for component in wiring_diagram.components:
            if component.helics_config_override is not None:
                raise click.UsageError(
                    f"Component '{component.name}' has 'helics_config_override'. "
                    "Multicontainer builds do not support per-component HELICS overrides. "
                    "Broker configuration is controlled by the broker service at runtime."
                )

        if simulation_id is None:
            simulation_id = str(uuid4())
        click.echo(f"Simulation ID: {simulation_id}")
        simulation_dir = os.path.join(target_directory, simulation_id)

        if not Path(simulation_dir).exists():
            os.makedirs(simulation_dir, exist_ok=True)

        validate_optional_inputs(wiring_diagram)
        edit_docker_files(wiring_diagram, component_types)
        create_docker_compose_file(
            wiring_diagram, simulation_dir, broker_port, component_types
        )
        create_kubernetes_deployment(
            wiring_diagram, simulation_dir, broker_port, simulation_id
        )

    else:
        runner_config = generate_runner_config(
            wiring_diagram, component_types, target_directory=target_directory
        )

        with open(f"{target_directory}/system_runner.json", "w") as f:
            f.write(runner_config.model_dump_json(indent=2))


def validate_optional_inputs(wiring_diagram: WiringDiagram):
    """Validate required host and container_port for multi-container."""
    for component in wiring_diagram.components:
        assert hasattr(component, "host"), (
            f"host parameter required for component {component.name} "
            "for multi-continer model build"
        )
        assert hasattr(component, "container_port"), (
            f"post parameter required for component {component.name} "
            "for multi-continer model build"
        )


def drop_null_values(model: dict) -> dict:
    """Recursively remove null values and convert snake_case keys to camelCase.

    This is necessary for generating Kubernetes yaml files.
    """
    clean_model = {}
    assert isinstance(model, dict), "input to this function should be a dict"
    for k, v in model.items():
        if "_" in k:
            key_name = k.split("_")
            if len(key_name[1]) > 2:
                key_name[1] = key_name[1].capitalize()
            else:
                key_name[1] = key_name[1].upper()
            key_name = "".join(key_name)
        else:
            key_name = k

        if isinstance(v, dict):
            clean_model[key_name] = drop_null_values(v)
        elif isinstance(v, list):
            new_list = []
            for val in v:
                new_list.append(drop_null_values(val))
            clean_model[key_name] = new_list
        elif v is not None:
            clean_model[key_name] = v
    return clean_model


def create_kubernetes_deployment(
    wiring_diagram: WiringDiagram,
    target_directory: Path | str,
    broker_port: int,
    simulation_id: str,
) -> None:
    """Create Kubernetes deployment YAML files for wiring diagram components.

    Saves deployment to yamls under `target_directory`/kubernetes.

    Parameters
    ----------
    wiring_diagram : WiringDiagram
    target_directory : Path or str
    broker_port : int
        HTTP port to be exposed in Kubernetes deployment.
    simulation_id : str
        UUID to create a unique Kubernetes service and pod deployment
    """
    kube_folder = os.path.join(target_directory, "kubernetes")
    if not os.path.exists(kube_folder):
        os.makedirs(kube_folder, exist_ok=True)

    kube_network_svc = f"{KUBERNETES_SERVICE_PREFIX}-{simulation_id}".lower()

    service = client.V1Service(
        api_version="v1",
        kind="Service",
        metadata=client.V1ObjectMeta(name=kube_network_svc),
        spec=client.V1ServiceSpec(
            type="NodePort",
            selector={"app": APP_NAME},
            ports=[
                client.V1ServicePort(
                    protocol="TCP",
                    port=broker_port,
                    target_port=broker_port,
                )
            ],
        ),
    )

    service_dict = drop_null_values(service.to_dict())
    with open(os.path.join(kube_folder, "service.yml"), "w") as f:
        yaml.dump(service_dict, f)

    broker_component = Component(
        name=BROKER_SERVICE, container_port=broker_port, type=BROKER_SERVICE, parameters={}
    )
    _create_single_kubernetes_deyployment(broker_component, kube_folder, simulation_id)
    for component in wiring_diagram.components:
        _create_single_kubernetes_deyployment(component, kube_folder, simulation_id)


def _create_single_kubernetes_deyployment(
    component: Component, kube_folder: Path | str, simulation_id: str
):
    """Create Kubernetes pod YAML file for a single component."""
    kube_network_svc = f"{KUBERNETES_SERVICE_PREFIX}-{simulation_id}".lower()
    fixed_container_name = component.name.replace("_", "-")
    my_container = client.V1Container(
        name=fixed_container_name,
        image=component.image,
        env=[
            client.V1EnvVar(name="PORT", value=str(component.container_port)),
            client.V1EnvVar(
                name="SERVICE_NAME",
                value=kube_network_svc,
            ),
        ],
        ports=[client.V1ContainerPort(container_port=component.container_port)],
    )

    pod = client.V1Pod(
        api_version="v1",
        kind="Pod",
        metadata=client.V1ObjectMeta(
            name=f"{fixed_container_name}-{simulation_id}-pod",
            labels={"app": APP_NAME},
        ),
        spec=client.V1PodSpec(
            containers=[my_container],
            hostname=fixed_container_name,
            subdomain=kube_network_svc,
        ),
    )

    pod_dict = drop_null_values(pod.to_dict())
    with open(os.path.join(kube_folder, f"{component.name}.yml"), "w") as f:
        yaml.dump(pod_dict, f)


def edit_docker_file(file_path: str | Path, component: Component):
    """Generate Dockerfile for component with OEDISI and component dependencies.

    The docker container installs oedisi, the requirements.txt, and run server.py
    Although this is fine in a hurry, it should generally be avoided for all
    components.

    Parameters
    ----------
    file_path : str | Path
        File path of Dockerfile to write for.
    component : type information
    """
    dir_path = os.path.abspath(os.path.join(file_path, os.pardir))
    server_file = os.path.join(dir_path, "server.py")
    assert os.path.exists(server_file), (
        f"Server.py file missing for {component.name}."
        "REST API implementation expected in a server.py file"
    )

    with open(file_path, "w") as f:
        f.write(f"FROM {BASE_DOCKER_IMAGE}\n")
        f.write("RUN apt-get update\n")
        f.write("RUN apt-get install -y git ssh\n")

        f.write("RUN pip install oedisi \n")

        f.write(f"RUN mkdir {component.type}\n")
        f.write(f"COPY  . ./{component.type}\n")
        f.write(f"WORKDIR ./{component.type}\n")
        f.write("RUN pip install -r requirements.txt\n")
        f.write(f"EXPOSE {component.container_port}/tcp\n")
        cmd = f"CMD {['python', 'server.py']}\n"
        cmd = cmd.replace("'", '"')
        f.write(cmd)


def edit_docker_files(wiring_diagram: WiringDiagram, component_types: dict[str, Any]):
    """Generate Dockerfiles for all unique component types in wiring diagram.

    This only works for BasicComponent types, i.e. only types with
    "component_definition.json".

    Parameter
    ---------
    wiring_diagram : WiringDiagram
    component_types : dict from component types to "BasicComponent" types.
    """
    parsed_components = []
    for component in wiring_diagram.components:
        if component.type not in parsed_components:
            parsed_components.append(component.type)
            component_type = component_types[component.type]
            docker_path = os.path.join(component_type._origin_directory, "Dockerfile")
            edit_docker_file(docker_path, component)


def create_docker_compose_file(
    wiring_diagram: WiringDiagram,
    target_directory: str,
    broker_port: int,
    component_types: dict,
):
    """Create docker-compose.yml configuration for multi-container simulation.

    Writes to `target_directory`/docker-compose.yml. This only works for BasicComponent
    types, i.e. only types with "component_definition.json".

    Parameters
    ----------
    wiring_diagram
    target_directory : str
    broker_port : int
    component_types : dict from str to BasicComponent classes
    """
    config = {"services": {}, "networks": {}}

    config["services"][f"{APP_NAME}_{BROKER_SERVICE}"] = {
        "build": {"context": f"../../{BROKER_SERVICE}/."},
        "image": f"{DOCKER_HUB_USER}/{APP_NAME}_{BROKER_SERVICE}",
        "hostname": f"{BROKER_SERVICE}",
        "environment": {"PORT": str(broker_port)},
        "ports": [f"{broker_port}:{broker_port}"],
        "networks": {"custom-network": {}},
    }

    for component in wiring_diagram.components:
        component_type = component_types[component.type]
        config["services"][f"{APP_NAME}_{component.name}"] = {
            "build": {"context": f"../../{component_type._origin_directory}/."},
            "image": f"{component.image}",
            "hostname": f"{component.name.replace('_', '-')}",
            "environment": {"PORT": str(component.container_port)},
            "ports": [f"{component.container_port}:{component.container_port}"],
            "networks": {"custom-network": {}},
        }

    config["networks"] = {
        "custom-network": {
            "driver": "bridge",
            "ipam": {
                "config": [
                    {
                        "subnet": "10.5.0.0/16",
                        "gateway": "10.5.0.1",
                    },
                ]
            },
        }
    }
    yaml_file_path = f"{target_directory}/docker-compose.yml"
    with open(yaml_file_path, "w") as file:
        yaml.dump(config, file)

    return yaml_file_path


@cli.command()
@click.option(
    "--runner",
    default="build/system_runner.json",
    type=click.Path(),
    help="Location of helics run json. Usually build/system_runner.json",
)
@click.option("--silent", is_flag=True, help="Do not print progress messages")
@click.option("--no-log-files", is_flag=True, help="Do not write federate log files")
@click.option("--no-kill-on-error", is_flag=True, help="Do not kill all federates on error")
def run(runner, silent, no_log_files, no_kill_on_error):
    """Run HELICS simulation from a runner json.

    Federates still running when the run ends, fails or is interrupted are stopped.

    Examples::

        oedisi run
    """
    raise SystemExit(
        run_simulation(
            runner,
            silent=silent,
            log_files=not no_log_files,
            kill_on_error=not no_kill_on_error,
        )
    )


@cli.command()
@click.option(
    "--runner",
    default="build/system_runner.json",
    type=click.Path(),
    help="Location of helics run json. Usually build/system_runner.json",
)
def run_with_pause(runner):
    """Run HELICS simulation with interactive time barrier control.

    Helics broker is run in the foreground, and we allow user input
    to block time.

    Examples::

        oedisi run-with-pause


        Enter next time: [0.0]: 1.0
        Setting time barrier to 1.0

            Name         : comp_abc
            Granted Time : 0.0
            Send Time    : 0.0


            Name         : comp_xyz
            Granted Time : 0.0
            Send Time    : 0.0

    """
    new_system, new_path, _ = remove_from_json(runner, "broker")
    with background_simulation(new_path) as simulation:
        broker = PausingBroker(len(new_system.federates))
        broker.run()
        succeeded = simulation.wait()
    if not succeeded:
        raise SystemExit(1)


@cli.command()
@click.option(
    "--runner",
    default="build/docker-compose.yml",  # build/kubernetes/deployment.yml
    type=click.Path(),
    help="path to the docker-compose or kubernetes deployment file",
)
@click.option(
    "-k",
    "--kubernetes",
    is_flag=True,
    default=False,
    show_default=True,
    help="Use the flag to launch in a kubernetes pod. ",
)
@click.option(
    "-d",
    "--docker-compose",
    is_flag=True,
    default=False,
    show_default=True,
    help="Use the flag to launch in a kubernetes pod. ",
)
def run_mc(runner, kubernetes, docker_compose):
    """Run multi-container simulation using docker-compose or Kubernetes."""
    assert os.path.exists(runner), f"The provied path {runner} does not exist."
    file_name = Path(runner).name.lower()
    os.system("docker system prune --all")
    os.system("docker network prune --all")
    if docker_compose:
        assert (
            file_name == "docker-compose.yml"
        ), f"{file_name} is not a valid docker-compose.yml file"
        build_path = os.path.dirname(os.path.abspath(runner))
        os.chdir(build_path)
        os.system("docker-compose up")
    elif kubernetes:
        assert (
            file_name == "deployment.yml"
        ), f"{file_name} is not a valid deployment.yml file for kubernetes."
        build_path = os.path.dirname(os.path.abspath(runner))
        os.system(f"kubectl apply -f {build_path}")
    else:
        raise Exception("Either -k or -d flag needs to be True.")


@cli.command()
@click.option(
    "--target-directory",
    default="build",
    type=click.Path(),
    help="Target directory to put the system in",
)
@click.option("--component-desc", type=click.Path(), help="Path to component description")
@click.option(
    "--parameters",
    default=None,
    help="Path to parameters JSON (default is parameters={})",
)
def test_description(target_directory, component_desc, parameters):
    r"""Test component intialization from component description.

    Examples::

        oedisi test-description --component-desc component/component_definition.json \\
            --parameters inputs.json

        Initialized broker
        Waiting for initialization
        Testing dynamic input names
        ✓
        Testing dynamic output names
        ✓


    \f

    Parameters
    ----------
    target_directory : str
        build location

    component_desc : str
        filepath to component_description.json to test

    parameters : str
        filepath to parameters json (default is parameters={})

    Process
    -------

    Get inputs and outputs from component_desc
    Create a wiring diagram for component
        and a "do-nothing" component with parameters for the corresponding
        inputs and outputs (basically recorder federate?)
    Create and run system with wiring diagram
    """
    with open(component_desc) as f:
        comp_desc = ComponentDescription.model_validate(json.load(f))
    comp_desc.directory = os.path.dirname(component_desc)

    if parameters is None:
        parameters = {}
    else:
        with open(parameters) as f:
            parameters = json.load(f)

    inputs = list(map(lambda x: x.port_name, comp_desc.dynamic_inputs))
    outputs = list(map(lambda x: x.port_name, comp_desc.dynamic_outputs))
    w = WiringDiagram.empty()
    component = Component(name="component", type="UserComponent", parameters=parameters)
    tester = Component(
        name="tester",
        type="MockComponent",
        parameters={
            "inputs": outputs,
            "outputs": {x.port_name: x.type for x in comp_desc.dynamic_inputs},
        },
    )
    w.add_component(component)
    w.add_component(tester)
    for i in outputs:
        w.add_link(component.port(i).connect(tester.port(i)))

    for i in inputs:
        w.add_link(tester.port(i).connect(component.port(i)))

    component_types = {
        "MockComponent": MockComponent,
        "UserComponent": basic_component(comp_desc, _bad_type_checker),
    }
    runner_config = generate_runner_config(
        w, component_types, target_directory=target_directory
    )
    runner_config, _ = remove_from_runner_config(runner_config, "broker")
    with open(f"{target_directory}/system_runner.json", "w") as f:
        f.write(runner_config.model_dump_json())

    with background_simulation(f"{target_directory}/system_runner.json"):
        broker = TestingBroker(len(runner_config.federates))
        federate_inputs, federate_outputs = broker.run()
    print("Testing dynamic input names")
    expected_inputs = sorted(list(map(lambda x: x.port_name, comp_desc.dynamic_inputs)))
    actual_inputs = sorted(
        list(map(lambda x: x.split("/")[1], federate_inputs["component"]))
    )
    assert (
        expected_inputs == actual_inputs
    ), f"Input mismatch: expected {expected_inputs}, got {actual_inputs}"
    print("✓")
    print("Testing dynamic output names")
    expected_outputs = sorted(
        list(map(lambda x: "component/" + x.port_name, comp_desc.dynamic_outputs))
    )
    actual_outputs = sorted(federate_outputs["component"])
    assert (
        expected_outputs == actual_outputs
    ), f"Output mismatch: expected {expected_outputs}, got {actual_outputs}"
    print("✓")


def remove_from_runner_config(runner_config, element):
    """Remove federate from configuration."""
    within_feds = [fed for fed in runner_config.federates if fed.name != element]
    without_feds = [fed for fed in runner_config.federates if fed.name == element]
    new_config = RunnerConfig(name=runner_config.name, federates=within_feds)
    return new_config, without_feds


def remove_from_json(system_json, element):
    """Remove federate from configuration and resave with revised.json."""
    with open(system_json) as f:
        runner_config = RunnerConfig.model_validate(json.load(f))
        new_config, without_feds = remove_from_runner_config(runner_config, element)

        new_path = system_json + "revised.json"
        click.echo(f"Saving new json to {new_path}")
        with open(new_path, "w") as f:
            f.write(new_config.model_dump_json())
        return new_config, new_path, without_feds


@cli.command()
@click.option(
    "--runner",
    default="build/system_runner.json",
    type=click.Path(),
    help="Location of helics run json. Usually build/system_runner.json",
)
@click.option("--foreground", type=str, help="Name of component to run in background")
def debug_component(runner, foreground):
    r"""
    Run system runner json with one component in the JSON.

    We remove one component from system_runner.json
    and then run the remaining federates in the background.
    and then run our debugging component in standard in / standard out.

    \f

    Parameters
    ----------
    runner : str
        filepath to system runner json

    foreground : str
        name of component
    """
    _, new_path, foreground_federates = remove_from_json(runner, foreground)
    assert len(foreground_federates) == 1
    foreground_fed = foreground_federates[0]
    directory = os.path.join(os.path.dirname(new_path), foreground_fed.directory)
    click.echo("Removing")
    click.echo(
        f"""
Name      : {foreground_fed.name}
Directory : {directory}
Command   : {foreground_fed.exec}
    """
    )

    click.echo("Starting system")
    with background_simulation(new_path) as simulation:
        click.echo(f"Running component {foreground_fed.name} in foreground")
        _ = subprocess.run(foreground_fed.exec.split(), cwd=directory)
        succeeded = simulation.wait()
    if not succeeded:
        raise SystemExit(1)


cli.add_command(evaluate_estimate)

if __name__ == "__main__":
    cli()
