#!/usr/bin/env python
# -*- coding: utf-8 -*-

from glob import glob

import os
import re
import sys
import shutil
import fnmatch
import datetime
import argparse
import subprocess

class Repo:
    def __init__(self) -> None:
        self.config = {}
        self.template_directory = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'templates')

        # read configuration
        confdir = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'conf')

        if os.path.exists(os.path.join(confdir, 'dist.conf')):
            with open(os.path.join(confdir, 'dist.conf'), 'r') as h:
                exec(h.read(), None, self.config)

        if os.path.exists(os.path.join(confdir, 'local.conf')):
            with open(os.path.join(confdir, 'local.conf'), 'r') as h:
                exec(h.read(), None, self.config)

        # placeholder for runtime configuration
        self.config['runtime'] = {}

        # parse commandline
        parser = argparse.ArgumentParser(description='import a package into the packages repository')
        parser.add_argument('--release', action='store_true', help='release mode (default: snapshots)')
        parser.add_argument('--activation', action='store_true', help='(re)generate activation packages')
        arguments, _ = parser.parse_known_args() # check for --activation option first
        if not arguments.activation:
            parser.add_argument('package', help='package file to import')
            parser.add_argument('name', help='package name')
            parser.add_argument('arch', help='OBS architecture')
            parser.add_argument('dist', help='OBS distribution')
        arguments = parser.parse_args()

        self.config['runtime']['release'] = arguments.release
        self.config['runtime']['activation'] = arguments.activation
        if not arguments.activation:
            self.config['runtime']['package'] = arguments.package
            self.config['runtime']['name'] = arguments.name
            self.config['runtime']['arch'] = arguments.arch
            self.config['runtime']['dist'] = arguments.dist

        # check configuration
        for key in ['repo_name', 'repo_path', 'repo_url', 'repo_version', 'repo_key']:
            if not self.config.get(key):
                self.fatal(f"missing configuration value '{key}'")
        for key in ['key', 'passfile']:
            if not self.config['repo_key'].get(key):
                self.fatal(f"missing configuration value 'repo_key.{key}'")
        if '-' not in self.config['repo_version']:
            self.fatal("invalid configuration value 'repo_version', expected 'version-release'")

        if arguments.activation:
            self.regenerate_activation_packages()
            return

        extension = os.path.splitext(arguments.package)[1]
        if extension == '.deb':
            self.add_deb_package()
        elif extension == '.rpm':
            self.add_rpm_package()
        else:
            self.fatal(f"unknown filetype '{extension}'")

    def info(self, message: str) -> None:
        print(f"info: {message}")
        sys.stdout.flush()

    def error(self, message: str) -> None:
        print(f"error: {message}", file=sys.stderr)
        sys.stderr.flush()

    def fatal(self, message: str) -> None:
        self.error(message)
        sys.exit(1)

    def run(self, command: list, cwd: str = '') -> int:
        return subprocess.call(command, stdout=sys.stdout, stderr=sys.stderr, cwd=cwd or None)

    def read_template(self, name: str) -> str:
        with open(os.path.join(self.template_directory, name), 'r') as template:
            return template.read()

    def remove_files(self, pattern: str) -> None:
        for filename in glob(pattern):
            try:
                os.remove(filename)
            except OSError:
                pass

    def sign_rpm_package(self, package: str) -> bool:
        """
        Signs an RPM package using GPG keys specified in the configuration.

        Args:
            package (str): The path to the RPM package to be signed.

        Returns:
            bool: True if the package has been signed.
        """
        key = self.config['repo_key']['key']
        passfile = self.config['repo_key']['passfile']
        command = [
            'rpm',
            '--addsign',
            '--define',
            f'%_gpg_name {key}',
            '--define',
            f'%_gpg_sign_cmd_extra_args --pinentry-mode loopback --passphrase-file={passfile}',
            package
        ]

        if self.run(command) != 0:
            self.error(f"unable to sign rpm package '{package}'")
            return False

        return True

    def is_urpmi_repository(self, dist: str) -> bool:
        """
        Returns True when the distribution uses an urpmi repository (Mageia).

        Args:
            dist (str): The OBS distribution.

        Returns:
            bool: True for urpmi based distributions.
        """
        return fnmatch.fnmatch(dist, 'Mageia_*')

    def rpm_package_directory(self, channel_directory: str, dist: str, arch: str) -> str:
        """
        Returns the directory holding the RPM packages of a distribution.

        urpmi repositories keep the packages at the root of the medium, next to media_info, while
        yum/dnf/zypp repositories keep them in a RPMS subdirectory.

        Args:
            channel_directory (str): The releases or snapshots directory.
            dist (str): The OBS distribution.
            arch (str): The OBS architecture.

        Returns:
            str: The path to the directory holding the RPM packages.
        """
        if self.is_urpmi_repository(dist):
            return os.path.join(channel_directory, dist, arch)
        return os.path.join(channel_directory, dist, arch, 'RPMS')

    def update_urpmi_repository(self, package_directory: str) -> None:
        """
        Updates an urpmi repository (Mageia) and its signing key.

        Args:
            package_directory (str): The directory containing the RPM packages.
        """
        key = self.config['repo_key']['key']
        media_info_directory = os.path.join(package_directory, 'media_info')

        if not shutil.which('genhdlist2'):
            self.fatal("'genhdlist2' is not installed, unable to create the urpmi repository")

        # update repository
        if self.run(['genhdlist2', '--clean', package_directory]) != 0:
            self.error(f"unable to update urpmi repository '{package_directory}'")

        # export key, urpmi imports media_info/pubkey when the medium is added
        if os.path.isdir(media_info_directory):
            self.run(['gpg', '--batch', '--yes', '--export', '--armor', '-u', key, '--output', os.path.join(media_info_directory, 'pubkey')])

    def update_rpm_repository(self, package_directory: str) -> None:
        """
        Updates and signs an RPM repository.

        Args:
            package_directory (str): The directory containing the RPM packages.
        """
        key = self.config['repo_key']['key']
        passfile = self.config['repo_key']['passfile']
        repository_directory = os.path.normpath(os.path.join(package_directory, '..'))

        # update repository
        self.run(['createrepo_c', repository_directory])

        # sign repository
        command = [
            'gpg',
            '-s',
            '-b',
            '--batch',
            '--yes',
            '--armor',
            '--pinentry-mode',
            'loopback',
            '--passphrase-file',
            passfile,
            '-u',
            key,
            os.path.join(repository_directory, 'repodata', 'repomd.xml')
        ]
        self.run(command)

        # export key if needed
        key_filename = os.path.join(repository_directory, 'repodata', 'repomd.xml.key')
        if not os.path.isfile(key_filename):
            self.run(['gpg', '--export', '--armor', '-u', key, '--output', key_filename])

    def rpm_package_header(self, package: str) -> dict:
        """
        Returns the name and canonical file name of an RPM package.

        urpmi resolves packages with '<name>-<version>-<release>.<arch>.rpm', so the file must keep
        this name in an urpmi repository.

        Args:
            package (str): The path to the RPM package.

        Returns:
            dict: The 'name' and 'filename' package fields.
        """
        command = ['rpm', '-qp', '--qf', '%{NAME} %{VERSION} %{RELEASE} %{ARCH}', package]
        output = []
        try:
            output = subprocess.check_output(command).decode().split()
        except subprocess.CalledProcessError:
            self.fatal(f"unable to read rpm package '{package}'")

        if len(output) != 4:
            self.fatal(f"unable to read rpm package '{package}'")

        return {
            'name': output[0],
            'filename': f'{output[0]}-{output[1]}-{output[2]}.{output[3]}.rpm'
        }

    def add_rpm_package(self) -> None:
        """
        Adds an RPM package to the repository.
        """
        release = self.config['runtime']['release']
        dist = self.config['runtime']['dist']
        arch = self.config['runtime']['arch']

        channel_directory = os.path.join(self.config['repo_path'], 'rpm', 'releases' if release else 'snapshots')
        package_directory = self.rpm_package_directory(channel_directory, dist, arch)
        package_name = os.path.basename(self.config['runtime']['package'])
        urpmi = self.is_urpmi_repository(dist)
        header = self.rpm_package_header(self.config['runtime']['package']) if urpmi else {}

        if not os.path.exists(package_directory):
            os.makedirs(package_directory)
        else:
            # clean old packages
            if urpmi:
                pattern = re.escape(header['name']) + r'-[^-]+-[^-]+\.[^-]+\.rpm'
            else:
                pattern = re.escape(package_name.rsplit('-', 1)[0]) + r'-[0-9\.]+(git)?\..*\.rpm'
            for filename in os.listdir(package_directory):
                if re.match(pattern, filename):
                    os.remove(os.path.join(package_directory, filename))

        # import rpm
        if urpmi:
            package_final = os.path.join(package_directory, header['filename'])
        else:
            package_final = os.path.join(
                package_directory,
                package_name.replace(dist, f"{dist}.{self.config['repo_name']}")
            )
        shutil.copyfile(self.config['runtime']['package'], package_final)
        self.sign_rpm_package(package_final)

        # create activation package if needed
        repo = self.config['repo_name']
        if not release:
            repo += '-snapshots'

        activation_rpm_file = f"repo-{repo}-{self.config['repo_version']}.noarch.rpm"
        if not os.path.isfile(os.path.join(package_directory, activation_rpm_file)):
            # remove old versions
            self.remove_files(os.path.join(package_directory, f'repo-{repo}-*.noarch.rpm'))

            activation_package = os.path.join(channel_directory, activation_rpm_file)
            if not os.path.isfile(activation_package):
                activation_package = self.create_repo_rpm(channel_directory, repo)

            if activation_package and os.path.isfile(activation_package):
                shutil.copyfile(activation_package, os.path.join(package_directory, activation_rpm_file))

        # update repository
        if self.is_urpmi_repository(dist):
            self.update_urpmi_repository(package_directory)
        else:
            self.update_rpm_repository(package_directory)

    def create_repo_rpm(self, path: str, repo: str) -> str:
        """
        Creates an RPM repository activation package

        Args:
            path (str): The destination directory where the generated RPM package will be placed.
            repo (str): The name of the repository for which the RPM package is being created.

        Returns:
            str: The path to the generated RPM package, or an empty string on failure.
        """
        version = self.config['repo_version']
        key = self.config['repo_key']['key']
        repo_url = os.path.join(self.config['repo_url'], 'rpm', 'releases' if self.config['runtime']['release'] else 'snapshots')

        repo_spec = self.read_template('rpm_spec_template')
        repo_spec = repo_spec.replace('REPO_NAME', repo)
        repo_spec = repo_spec.replace('REPO_URL', repo_url)
        repo_spec = repo_spec.replace('PKG_VERSION', version.split('-')[0])
        repo_spec = repo_spec.replace('PKG_RELEASE', version.split('-')[1])
        repo_spec = repo_spec.replace('DATE', datetime.date.today().strftime('%a %b %d %Y'))

        repo_key = ''
        try:
            repo_key = subprocess.check_output(['gpg', '--export', '--armor', '-u', key]).decode()
        except subprocess.CalledProcessError:
            self.fatal(f"unable to export key '{key}'")
        repo_spec = repo_spec.replace('REPO_KEY', repo_key)

        build_root = os.path.join(os.getenv('HOME'), 'rpmbuild')

        for directory in ['BUILD', 'RPMS', 'SOURCES', 'SPECS', 'SRPMS']:
            if not os.path.exists(os.path.join(build_root, directory)):
                os.makedirs(os.path.join(build_root, directory))

        # clean buildroot
        package_filename = os.path.join(build_root, 'RPMS', 'noarch', f'repo-{repo}-{version}.noarch.rpm')
        spec_filename = os.path.join(build_root, 'SPECS', f'repo-{repo}.spec')

        for filename in [package_filename, spec_filename]:
            if os.path.exists(filename):
                os.remove(filename)

        # add spec file
        with open(spec_filename, 'w') as destination:
            destination.write(repo_spec)

        # make rpm package
        command = [
            'rpmbuild',
            '-bb',
            spec_filename,
            '--define',
            f'%_topdir {build_root}',
            '--define',
            '%_source_filedigest_algorithm 0',
            '--define',
            '%_binary_filedigest_algorithm 0',
            '--define',
            '%_source_payload w0.bzdio',
            '--define',
            '%_binary_payload w0.bzdio'
        ]
        result = self.run(command)

        package_destination = os.path.join(path, f'repo-{repo}-{version}.noarch.rpm')
        if result != 0 or not os.path.exists(package_filename):
            self.error('rpm activation package failed')
            package_destination = ''
        else:
            shutil.move(package_filename, package_destination)
            self.sign_rpm_package(package_destination)

        # clean
        for filename in [package_filename, spec_filename]:
            if os.path.exists(filename):
                os.remove(filename)

        return package_destination

    def freight_configuration(self) -> str:
        """
        Returns the Freight configuration template, from the configuration if overridden, from the templates directory otherwise.

        Returns:
            str: The content of the Freight configuration template.
        """
        freight_conf = self.config.get('freight_conf_template', '')

        if not isinstance(freight_conf, str) or not freight_conf.strip():
            freight_conf = self.read_template('freight_conf_template')

        if not freight_conf.endswith('\n'):
            freight_conf += '\n'

        return freight_conf

    def freight_add(self, cache_directory: str, package: str, distribution: str) -> int:
        command = [
            'freight-add',
            '-c',
            os.path.join(cache_directory, 'conf', 'freight.conf'),
            package,
            f'apt/{distribution}'
        ]
        return self.run(command)

    def freight_cache(self, cache_directory: str, distribution: str) -> int:
        command = [
            'freight-cache',
            '-c',
            os.path.join(cache_directory, 'conf', 'freight.conf'),
            '-g',
            self.config['repo_key']['key'],
            '-p',
            self.config['repo_key']['passfile'],
            f'apt/{distribution}'
        ]
        return self.run(command)

    def deb_releases(self, prefixes: object, uppercase: bool = False) -> str:
        """
        Formats the Debian versions and code names list used by the activation package postinst script.

        Args:
            prefixes (object): A prefix or a tuple of prefixes identifying the distributions.
            uppercase (bool): Set to True when the whole version number is used as is (Ubuntu).

        Returns:
            str: A comma separated list of 'version:codename' items.
        """
        releases = []

        for name, codename in self.config.get('deb_names', {}).items():
            if not name.startswith(prefixes):
                continue

            parts = re.split('_|\\.', name)
            if uppercase:
                version = name.split('_')[-1].upper()
            elif '.' in name:
                version = parts[-2]
            else:
                version = parts[-1]

            releases.append(f'{version}:{codename}')

        return ','.join(releases)

    def add_deb_package(self) -> None:
        """
        Adds a DEB package to the repository.
        """
        release = self.config['runtime']['release']
        package = self.config['runtime']['package']
        name = self.config['runtime']['name']
        arch = self.config['runtime']['arch']
        obs_dist = self.config['runtime']['dist']

        backend = 'debian' if fnmatch.fnmatch(obs_dist, 'Debian_*') else 'raspbian' if fnmatch.fnmatch(obs_dist, 'Raspbian_*') else 'ubuntu'
        if obs_dist not in self.config.get('deb_names', {}):
            self.fatal(f"unable to import package '{package}', unknown distribution '{obs_dist}'")

        distribution = self.config['deb_names'][obs_dist]
        if not release:
            distribution += '-snapshots'

        cache_directory = os.path.join(self.config['repo_path'], 'deb', backend)
        lib_directory = os.path.join(cache_directory, 'conf', 'lib')
        deb_directory = os.path.join(lib_directory, 'apt', distribution)

        if not os.path.exists(lib_directory):
            os.makedirs(lib_directory)

            freight_conf = self.freight_configuration()
            freight_conf = freight_conf.replace('CACHE_DIR', cache_directory)
            freight_conf = freight_conf.replace('LIB_DIR', lib_directory)
            freight_conf = freight_conf.replace('KEY_NAME', self.config['repo_key']['key'])
            if backend == 'raspbian':
                freight_conf = freight_conf.replace('ARCHS_LIST', 'armhf arm64')
            else:
                freight_conf = freight_conf.replace('ARCHS_LIST', 'i386 amd64 armhf arm64')

            with open(os.path.join(cache_directory, 'conf', 'freight.conf'), 'w') as freight_conf_file:
                freight_conf_file.write(freight_conf)
        else: # clean old packages
            deb_arch = self.config.get('deb_archs', {}).get(arch, arch)
            self.remove_files(os.path.join(deb_directory, f'{name}_*_{deb_arch}.*.deb'))

        # import deb file
        self.freight_add(cache_directory, package, distribution)

        # create activation package if needed
        repo = self.config['repo_name'].lower()
        if not release:
            repo += '-snapshots'

        activation_deb_file = f"repo-{repo}_{self.config['repo_version']}_all.deb"
        if not os.path.isfile(os.path.join(deb_directory, activation_deb_file)):
            # remove old versions
            self.remove_files(os.path.join(deb_directory, f'repo-{repo}*_all.deb'))

            activation_package = os.path.join(cache_directory, activation_deb_file)
            if not os.path.isfile(activation_package):
                activation_package = self.create_repo_deb(cache_directory, repo)

            if activation_package and os.path.isfile(activation_package):
                self.freight_add(cache_directory, activation_package, distribution)

        # update repository
        self.freight_cache(cache_directory, distribution)

    def create_repo_deb(self, path: str, repo: str) -> str:
        """
        Creates a DEB repository activation package

        Args:
            path (str): The destination directory where the generated DEB package will be placed.
            repo (str): The name of the repository for which the DEB package is being created.

        Returns:
            str: The path to the generated DEB package, or an empty string on failure.
        """
        version = self.config['repo_version']
        key = self.config['repo_key']['key']
        install_file = f'{repo}.gpg /usr/share/{repo}'

        deb_changelog = self.read_template('deb_changelog_template')
        deb_changelog = deb_changelog.replace('REPO_NAME', repo)
        deb_changelog = deb_changelog.replace('VERSION_FULL', version)

        deb_control = self.read_template('deb_control_template')
        deb_control = deb_control.replace('REPO_NAME', repo)
        deb_control = deb_control.replace('VERSION_FULL', version)

        deb_postinst = self.read_template('deb_postinst_template')
        deb_postinst = deb_postinst.replace('REPO_NAME', repo)
        deb_postinst = deb_postinst.replace('DEBIAN_RELEASES', self.deb_releases('Debian_'))
        deb_postinst = deb_postinst.replace('UBUNTU_RELEASES', self.deb_releases(('Ubuntu_', 'xUbuntu_'), True))
        deb_postinst = deb_postinst.replace('RASPBIAN_RELEASES', self.deb_releases('Raspbian_'))
        deb_postinst = deb_postinst.replace('REPO_URL', self.config['repo_url'])
        deb_postinst = deb_postinst.replace('SNAPSHOT', '' if self.config['runtime']['release'] else '-snapshots')

        deb_postrm = self.read_template('deb_postrm_template')
        deb_postrm = deb_postrm.replace('REPO_NAME', repo)

        deb_compat = self.read_template('deb_compat_template').strip()

        build_root = '/tmp'
        build_dir = f'repo-{repo}_{version}_all'
        build_path = os.path.join(build_root, build_dir)

        if os.path.exists(build_path):
            shutil.rmtree(build_path)
        os.makedirs(os.path.join(build_path, 'debian'))

        # add changelog file
        with open(os.path.join(build_path, 'debian', 'changelog'), 'w') as destination:
            destination.write(deb_changelog)

        # add copyright file
        shutil.copyfile(
            os.path.join(self.template_directory, 'deb_copyright_template'),
            os.path.join(build_path, 'debian', 'copyright')
        )

        # add control file
        with open(os.path.join(build_path, 'debian', 'control'), 'w') as destination:
            destination.write(deb_control)

        # add postinst file
        with open(os.path.join(build_path, 'debian', 'postinst'), 'w') as destination:
            destination.write(deb_postinst)
        os.chmod(os.path.join(build_path, 'debian', 'postinst'), 0o755)

        # add postrm file
        with open(os.path.join(build_path, 'debian', 'postrm'), 'w') as destination:
            destination.write(deb_postrm)
        os.chmod(os.path.join(build_path, 'debian', 'postrm'), 0o775)

        # add install file
        with open(os.path.join(build_path, 'debian', 'install'), 'w') as destination:
            destination.write(install_file + '\n')
        os.chmod(os.path.join(build_path, 'debian', 'install'), 0o644)

        # add compat file
        with open(os.path.join(build_path, 'debian', 'compat'), 'w') as destination:
            destination.write(deb_compat + '\n')

        # add rules
        shutil.copyfile(
            os.path.join(self.template_directory, 'deb_rules_template'),
            os.path.join(build_path, 'debian', 'rules')
        )
        os.chmod(os.path.join(build_path, 'debian', 'rules'), 0o755)

        # add key
        key_filename = os.path.join(build_path, f'{repo}.gpg')
        keyring_filename = os.path.join(path, 'keyring.gpg')
        if os.path.isfile(keyring_filename):
            shutil.copyfile(keyring_filename, key_filename)
        else:
            self.run(['gpg', '--export', '-u', key, '--output', key_filename])

        # make deb package
        command = ['dpkg-buildpackage', '-b', '-d', '-us', '-uc']
        if os.geteuid() != 0 and shutil.which('fakeroot'):
            command.append('-rfakeroot')
        result = self.run(command, build_path)

        package_filename = build_path + '.deb'
        if result != 0 or not os.path.exists(package_filename):
            self.error('deb activation package failed')
            package_destination = ''
        else:
            package_destination = os.path.normpath(os.path.join(path, '..', build_dir + '.deb'))
            shutil.move(package_filename, package_destination)

        # clean
        shutil.rmtree(build_path)

        return package_destination

    def regenerate_activation_packages(self) -> None:
        """
        Regenerates the activation packages of every existing distribution, then updates the repositories.
        """
        release = self.config['runtime']['release']

        # deb repositories
        for backend in ['debian', 'raspbian', 'ubuntu']:
            cache_directory = os.path.join(self.config['repo_path'], 'deb', backend)
            apt_directory = os.path.join(cache_directory, 'conf', 'lib', 'apt')
            if not os.path.isdir(apt_directory):
                continue

            distributions = []
            for distribution in sorted(os.listdir(apt_directory)):
                if not os.path.isdir(os.path.join(apt_directory, distribution)):
                    continue
                snapshots = distribution.endswith('-snapshots')
                if (release and snapshots) or (not release and not snapshots):
                    continue
                distributions.append(distribution)

            if not distributions:
                continue

            repo = self.config['repo_name'].lower()
            if not release:
                repo += '-snapshots'

            activation_package = self.create_repo_deb(cache_directory, repo)
            if not activation_package:
                continue

            for distribution in distributions:
                self.info(f"updating deb repository '{backend}/{distribution}'")
                self.remove_files(os.path.join(apt_directory, distribution, f'repo-{repo}*_all.deb'))
                self.freight_add(cache_directory, activation_package, distribution)
                self.freight_cache(cache_directory, distribution)

        # rpm repositories
        channel_directory = os.path.join(self.config['repo_path'], 'rpm', 'releases' if release else 'snapshots')
        if not os.path.isdir(channel_directory):
            return

        package_directories = []
        for distribution in sorted(os.listdir(channel_directory)):
            distribution_directory = os.path.join(channel_directory, distribution)
            if not os.path.isdir(distribution_directory):
                continue
            for arch in sorted(os.listdir(distribution_directory)):
                package_directory = self.rpm_package_directory(channel_directory, distribution, arch)
                if glob(os.path.join(package_directory, '*.rpm')):
                    package_directories.append((distribution, package_directory))

        if not package_directories:
            return

        repo = self.config['repo_name']
        if not release:
            repo += '-snapshots'

        activation_package = self.create_repo_rpm(channel_directory, repo)
        if not activation_package:
            return

        for distribution, package_directory in package_directories:
            self.info(f"updating rpm repository '{os.path.relpath(package_directory, channel_directory)}'")
            self.remove_files(os.path.join(package_directory, f'repo-{repo}-*.noarch.rpm'))
            shutil.copyfile(activation_package, os.path.join(package_directory, os.path.basename(activation_package)))
            if self.is_urpmi_repository(distribution):
                self.update_urpmi_repository(package_directory)
            else:
                self.update_rpm_repository(package_directory)

Repo()
