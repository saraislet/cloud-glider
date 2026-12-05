from setuptools import setup

setup(
    name='local-consoleme',
    version='0.3.0',
    packages=['local_consoleme'],
    package_data={'local_consoleme': ['diagnostics.html', 'diagnostics.js', 'recent_errors.html', 'recent_errors.js']},
    entry_points={'consoleme.plugins': [
        'local_aws=local_consoleme.access:LocalAws',
        'local_group_mapping=local_consoleme.access:LocalGroupMapping',
        'local_diagnostics=local_consoleme.diagnostics:DiagnosticsRoutes',
    ]},
)
