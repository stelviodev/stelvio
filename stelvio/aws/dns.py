import re

import pulumi_aws
from pulumi import Input, InvokeOutputOptions, Output, ResourceOptions

from stelvio.dns import Dns, Record


class Route53Dns:
    def __init__(self, zone_id: str):
        self.zone_id = zone_id

    def create_record(  # noqa: PLR0913
        self,
        resource_name: str,
        name: Input[str],
        record_type: Input[str],
        value: Input[str],
        ttl: int = 1,
        *,
        opts: ResourceOptions | None = None,
    ) -> Record:
        record = pulumi_aws.route53.Record(
            resource_name,
            zone_id=self.zone_id,
            name=name,
            type=record_type,
            records=[value],
            ttl=ttl,
            opts=opts,
        )
        return Record(record, record.name)


def create_endpoint_record(  # noqa: PLR0913
    dns: Dns,
    resource_name: str,
    name: Input[str],
    record_type: Input[str],
    value: Input[str],
    ttl: int = 1,
    *,
    endpoint_zone_id: Input[str],
    opts: ResourceOptions,
) -> Record:
    """Point a custom domain at an AWS endpoint.

    A CNAME, except at the apex of a Route 53 zone: DNS allows none there, so it is an alias A
    record, which needs `endpoint_zone_id`, the hosted zone ID AWS gives the endpoint.
    """
    # Exact type: a subclass overrides create_record to decide the record itself.
    if type(dns) is not Route53Dns or record_type != "CNAME":
        return dns.create_record(resource_name, name, record_type, value, ttl, opts=opts)

    # shortcut: reads the whole zone once per custom domain, cache per zone if big zones get slow
    found = pulumi_aws.route53.get_records_output(
        zone_id=dns.zone_id,
        name_regex=Output.from_input(name).apply(lambda n: rf"(?i)^{re.escape(n.rstrip('.'))}\.$"),
        opts=InvokeOutputOptions(parent=opts.parent),
    )
    # Only a zone's apex has an SOA record.
    at_apex = found.resource_record_sets.apply(lambda rs: any(r.type == "SOA" for r in rs or []))
    alias = {"name": value, "zone_id": endpoint_zone_id, "evaluate_target_health": False}
    record = pulumi_aws.route53.Record(
        resource_name,
        zone_id=dns.zone_id,
        name=name,
        type=at_apex.apply(lambda apex: "A" if apex else "CNAME"),
        records=at_apex.apply(lambda apex: None if apex else [value]),
        ttl=at_apex.apply(lambda apex: None if apex else ttl),
        aliases=at_apex.apply(lambda apex: [alias] if apex else None),
        opts=opts,
    )
    return Record(record, record.name)
