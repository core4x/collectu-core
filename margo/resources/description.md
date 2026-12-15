# Collectu Core

Collectu is a no-code platform for fast and flexible data collection, combination, processing, analysis,
visualization and storage at the industrial edge - from machines, sensors, protocols, APIs, files and databases to
the systems that need the data.

A pipeline is a set of modules - inputs, processors and outputs - that you connect in the user interface, without
writing code. Modules for OPC UA, MQTT, Kafka, databases, files, cameras and many more are downloaded from the
Collectu Hub as you use them.

## After the installation

Open the user interface on the port you configured (default `8181`) and log in with the admin username and password
you set during the installation.

To download modules and, if you allow it, to manage this app from [collectu.de](https://collectu.de), enter the API
access token of your profile there. The API and the user interface are downloaded on the first start with your Git
access token from collectu.de, base64-encoded.

## Monitoring

Collectu exports the metrics of its modules - throughput, processing time, queue wait, errors - and its logs with
OpenTelemetry to the collector of the device, and only there. Switch it off with the setting OpenTelemetry.

## Security

Run Collectu inside a trusted, access-controlled network and keep authentication enabled. Container images are signed;
see [SECURITY.md](https://github.com/core4x/collectu-core/blob/main/SECURITY.md) to verify them.

More at [collectu.de/docs](https://collectu.de/docs).
