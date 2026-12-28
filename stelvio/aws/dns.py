import re
from typing import Any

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


def create_endpoint_record(
    dns: Dns,
    *,
    endpoint_zone_id: Input[str],
    opts: ResourceOptions,
    **record: Any,  # noqa: ANN401  # an own adapter may take more than create_record's
) -> Record:
    """Point a custom domain at an AWS endpoint.

    `record` holds the arguments of `create_record`. The record is a CNAME, except at the apex
    of a Route 53 zone: DNS allows none there, so it is an alias A record, which needs
    `endpoint_zone_id`, the hosted zone ID AWS gives the endpoint.
    """
    # Exact type: a subclass overrides create_record to decide the record itself.
    if type(dns) is Route53Dns and record.get("record_type") == "CNAME":
        return _create_route53_endpoint_record(dns.zone_id, endpoint_zone_id, opts, **record)
    # Untouched: `customize` may hold arguments only the user's own adapter knows.
    return dns.create_record(**record, opts=opts)


def _create_route53_endpoint_record(  # noqa: PLR0913
    zone_id: Input[str],
    endpoint_zone_id: Input[str],
    opts: ResourceOptions,
    *,
    resource_name: str,
    name: Input[str],
    record_type: str,
    value: Input[str],
    ttl: int = 1,
) -> Record:
    # shortcut: reads the whole zone once per custom domain, cache per zone if big zones get slow
    found = pulumi_aws.route53.get_records_output(
        zone_id=zone_id,
        name_regex=Output.from_input(name).apply(lambda n: rf"(?i)^{re.escape(n.rstrip('.'))}\.$"),
        opts=InvokeOutputOptions(parent=opts.parent),
    )
    # Only a zone's apex has an SOA record. No match at all is None, not [].
    at_apex = found.resource_record_sets.apply(lambda rs: any(r.type == "SOA" for r in rs or []))
    alias = {"name": value, "zone_id": endpoint_zone_id, "evaluate_target_health": False}
    record = pulumi_aws.route53.Record(
        resource_name,
        zone_id=zone_id,
        name=name,
        type=at_apex.apply(lambda apex: "A" if apex else record_type),
        records=at_apex.apply(lambda apex: None if apex else [value]),
        ttl=at_apex.apply(lambda apex: None if apex else ttl),
        aliases=at_apex.apply(lambda apex: [alias] if apex else None),
        opts=opts,
    )
    return Record(record, record.name)
